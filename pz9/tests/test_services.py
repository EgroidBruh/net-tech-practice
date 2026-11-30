from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
import pytest
from application.common import TOKEN
from application.tables import Job, Outbox, IncidentHistory, CallLog
from application.schemas import JobRequest

H = {"Authorization": "Bearer " + TOKEN}


def test_login_contacts_blocking_and_last_admin(cluster, employee):
    clients, _, _, _ = cluster
    c = clients["users"]
    response = c.post("/employees", json=employee, headers=H)
    assert response.status_code == 201, response.text
    e = response.json()
    assert len(e["contacts"]) == 2 and e["phone_number"] == employee["mobile_phone"]
    assert "password_hash" not in e
    login = c.post(
        "/auth/login",
        json={"email": employee["email"], "password": employee["password"]},
        headers=H,
    ).json()
    session = {**H, "X-Session-Token": login["access_token"]}
    assert c.get("/auth/me", headers=session).status_code == 200
    c.patch("/employees/" + e["id"], json={"primary_contact": "work"}, headers=H)
    assert (
        c.get("/employees/" + e["id"], headers=H).json()["phone_number"]
        == employee["work_phone"]
    )
    assert (
        c.patch(
            "/employees/" + e["id"], json={"status": "BLOCKED"}, headers=H
        ).status_code
        == 200
    )
    assert c.get("/auth/me", headers=session).status_code == 401
    assert (
        c.post(
            "/auth/login",
            json={"email": employee["email"], "password": employee["password"]},
            headers=H,
        ).status_code
        == 401
    )
    admins = [e for e in c.get("/employees", headers=H).json() if e["role"] == "ADMIN"]
    assert (
        c.patch(
            "/employees/" + admins[0]["id"], json={"status": "BLOCKED"}, headers=H
        ).status_code
        == 409
    )
    assert c.delete("/employees/" + admins[0]["id"], headers=H).status_code == 409


def test_uniqueness_across_contacts(cluster, employee):
    c = cluster[0]["users"]
    assert c.post("/employees", json=employee, headers=H).status_code == 201
    other = {
        **employee,
        "email": "other@example.org",
        "sip_extension": "1001",
        "work_phone": employee["mobile_phone"],
        "mobile_phone": "+79001234568",
    }
    assert c.post("/employees", json=other, headers=H).status_code == 409


def setup_duty(cluster, employee):
    clients, _, _, _ = cluster
    first = clients["users"].post("/employees", json=employee, headers=H).json()
    second = (
        clients["users"]
        .post(
            "/employees",
            json={
                **employee,
                "email": "backup@example.org",
                "sip_extension": "1001",
                "work_phone": "+73431234568",
                "mobile_phone": "+79001234568",
            },
            headers=H,
        )
        .json()
    )
    now = datetime.now(timezone.utc)
    schedule = (
        clients["duty"]
        .post(
            "/schedules",
            json={
                "title": "Тест",
                "start_date": (now - timedelta(days=1)).date().isoformat(),
                "end_date": (now + timedelta(days=1)).date().isoformat(),
            },
            headers=H,
        )
        .json()
    )
    shift = {
        "schedule_id": schedule["id"],
        "employee_id": first["id"],
        "start_time": (now - timedelta(hours=1)).isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "role_type": "PRIMARY",
    }
    response = clients["duty"].post("/duty/shifts", json=shift, headers=H)
    assert response.status_code == 201, response.text
    clients["duty"].put("/duty/default", json={"employee_id": second["id"]}, headers=H)
    return first, second, schedule, shift


def test_schedule_roles_period_and_blocked_fallback(cluster, employee):
    first, second, schedule, shift = setup_duty(cluster, employee)
    c = cluster[0]["duty"]
    users = cluster[0]["users"]
    assert (
        c.post(
            "/duty/shifts", json={**shift, "employee_id": second["id"]}, headers=H
        ).status_code
        == 409
    )
    assert (
        c.post(
            "/duty/shifts",
            json={**shift, "employee_id": second["id"], "role_type": "SECONDARY"},
            headers=H,
        ).status_code
        == 201
    )
    assert c.get("/duty/responders", headers=H).json()[0]["employee_id"] == first["id"]
    assert (
        c.put(
            "/schedules/" + schedule["id"],
            json={
                "title": "Short",
                "start_date": "2000-01-01",
                "end_date": "2000-02-01",
            },
            headers=H,
        ).status_code
        == 409
    )
    users.patch("/employees/" + first["id"], json={"status": "BLOCKED"}, headers=H)
    assert c.get("/duty/current", headers=H).json()["employee_id"] == second["id"]
    assert cluster[0]["users"].get("/alerts", headers=H).json()
    assert (
        c.post(
            "/duty/shifts",
            json={
                **shift,
                "start_time": "2000-01-01T00:00:00Z",
                "end_time": "2000-01-01T01:00:00Z",
            },
            headers=H,
        ).status_code
        == 422
    )


def test_missing_duty_alert_deduplicated(cluster):
    clients = cluster[0]
    for _ in range(3):
        assert clients["duty"].get("/duty/current", headers=H).status_code == 503
    assert len(clients["users"].get("/alerts", headers=H).json()) == 2


def create_incident(clients, actor=None, severity="CRITICAL"):
    return clients["incidents"].post(
        "/incidents",
        json={
            "source": "Swagger",
            "error_code": "503",
            "title": "Сбой",
            "description": None,
            "severity": severity,
        },
        headers={**H, **({"X-Actor-ID": actor} if actor else {})},
    )


def test_incident_history_actor_comments_and_atomic_outbox(cluster, employee):
    clients, runtimes, _, _ = cluster
    e = clients["users"].post("/employees", json=employee, headers=H).json()
    response = create_incident(clients, e["id"])
    assert response.status_code == 201, response.text
    i = response.json()
    assert i["status"] == "OPEN"
    headers = {**H, "X-Actor-ID": e["id"]}
    clients["incidents"].patch(
        "/incidents/" + i["id"],
        json={"status": "IN_PROGRESS", "comment": "Начал работу"},
        headers=headers,
    )
    clients["incidents"].patch(
        "/incidents/" + i["id"], json={"comment": "Проверил сервер"}, headers=headers
    )
    history = (
        clients["incidents"].get("/incidents/" + i["id"] + "/history", headers=H).json()
    )
    assert (
        len(history) == 3
        and history[1]["status_from"] == "OPEN"
        and history[1]["status_to"] == "IN_PROGRESS"
    )
    assert (
        history[2]["employee_id"] == e["id"]
        and history[2]["comment"] == "Проверил сервер"
    )
    with runtimes["incidents"].sessions() as db:
        assert db.query(Outbox).count() == 1 and db.query(IncidentHistory).count() == 3
    assert (
        clients["incidents"]
        .patch("/incidents/" + i["id"], json={"status": None}, headers=H)
        .status_code
        == 422
    )


def test_noncritical_no_outbox_and_promotion(cluster):
    clients, runtimes, _, _ = cluster
    i = create_incident(clients, severity="INFO").json()
    with runtimes["incidents"].sessions() as db:
        assert db.query(Outbox).count() == 0
    clients["incidents"].patch(
        "/incidents/" + i["id"],
        json={"severity": "CRITICAL", "comment": "Подтвержден сбой"},
        headers=H,
    )
    with runtimes["incidents"].sessions() as db:
        assert db.query(Outbox).count() == 1


@pytest.mark.parametrize(
    "outcome", ["BUSY", "NO_ANSWER", "UNCONFIRMED", "FAILED", "CONFIRMED"]
)
def test_retries_chain_and_confirmation(cluster, employee, monkeypatch, outcome):
    from application import escalation

    clients, runtimes, apps, remote = cluster
    first, second, _, _ = setup_duty(cluster, employee)
    policy = clients["escalation"].post(
        "/policies",
        json={
            "name": "Critical",
            "timeout_seconds": 20,
            "max_retry_count": 1,
            "retry_delay_seconds": 1,
            "is_default": True,
            "employee_ids": [second["id"]],
        },
        headers=H,
    )
    assert policy.status_code == 201, policy.text
    i = create_incident(clients).json()
    job_id = uuid4()
    payload = {
        "id": str(job_id),
        "incident_id": i["id"],
        "title": i["title"],
        "description": None,
        "severity": "CRITICAL",
        "policy_id": None,
    }
    assert (
        clients["escalation"].post("/jobs", json=payload, headers=H).status_code == 202
    )
    assert (
        clients["escalation"].post("/jobs", json=payload, headers=H).status_code == 202
    )
    assert (
        clients["escalation"]
        .post("/jobs", json={**payload, "title": "Другой"}, headers=H)
        .status_code
        == 409
    )
    calls = {}
    seen = []

    def telephone(service, method, path, data=None, actor=None):
        if service != "telephony":
            return remote(service, method, path, data, actor)
        if method == "GET":
            if path.split("/")[-1] not in calls:
                from fastapi import HTTPException

                raise HTTPException(404, "not found")
            return calls[path.split("/")[-1]]
        seen.append(data)
        status = outcome if data["employee_id"] == first["id"] else "CONFIRMED"
        call = {
            **data,
            "status": status,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "last_error": None,
        }
        calls[data["id"]] = call
        return call

    monkeypatch.setattr(escalation, "remote", telephone)
    for _ in range(5):
        with runtimes["escalation"].sessions() as db:
            job = db.get(Job, job_id)
            if job.finished_at:
                break
            apps["escalation"].state.process_job(db, job)
            db.commit()
    jobs = clients["escalation"].get("/jobs", headers=H).json()
    assert len(jobs) == 1 and jobs[0]["status"] == "CONFIRMED"
    assert len(seen) == (1 if outcome == "CONFIRMED" else 3)
    assert all(c["originate_timeout"] == 20 for c in seen)
    if outcome != "CONFIRMED":
        assert seen[-1]["employee_id"] == second["id"]


def test_postgres_call_store_contract_with_sqlite(tmp_path):
    from telephony.postgres_store import PostgresCallStore
    from telephony.schemas import CallRequest
    from telephony.store import CallConflict

    store = PostgresCallStore("sqlite:///" + str(tmp_path / "calls.db"))
    store.initialize()
    request = CallRequest(
        id=uuid4(),
        incident_id=uuid4(),
        employee_id=uuid4(),
        employee_name="Duty",
        phone_number="+79001234567",
        sip_extension="1000",
        title="Test",
        description=None,
        severity="CRITICAL",
    )
    first = store.create(request)
    assert first["status"] == "QUEUED"
    assert store.create(request)["id"] == first["id"]
    assert store.claim()["id"] == first["id"] and store.claim() is None
    now = datetime.now(timezone.utc)
    store.update(
        request.id,
        status="CONFIRMED",
        answered_at=(now - timedelta(seconds=4)).isoformat(),
        confirmed_at=now.isoformat(),
        finished_at=now.isoformat(),
        dtmf_digit="#",
    )
    result = store.get(request.id)
    assert result["dtmf_confirmed"] and result["duration"] == 4
    with pytest.raises(CallConflict):
        store.create(request.model_copy(update={"sip_extension": "1001"}))


def test_missing_policy_finishes_and_notifies_admin(cluster):
    clients, runtimes, apps, _ = cluster
    incident = create_incident(clients).json()
    job_id = uuid4()
    response = clients["escalation"].post(
        "/jobs",
        json={
            "id": str(job_id),
            "incident_id": incident["id"],
            "title": "Missing policy",
            "severity": "CRITICAL",
            "policy_id": str(uuid4()),
        },
        headers=H,
    )
    assert response.status_code == 202
    with runtimes["escalation"].sessions() as db:
        job = db.get(Job, job_id)
        apps["escalation"].state.process_job(db, job)
        db.commit()
        assert job.status == "FAILED" and job.finished_at
    assert clients["users"].get("/alerts", headers=H).json()


def test_resolved_incident_does_not_retry_or_call(cluster, employee, monkeypatch):
    clients, runtimes, apps, remote = cluster
    incident = create_incident(clients).json()
    job_id = uuid4()
    clients["escalation"].post(
        "/jobs",
        json={
            "id": str(job_id),
            "incident_id": incident["id"],
            "title": "Resolved",
            "severity": "CRITICAL",
        },
        headers=H,
    )
    clients["incidents"].patch(
        "/incidents/" + incident["id"], json={"status": "RESOLVED"}, headers=H
    )
    with runtimes["escalation"].sessions() as db:
        job = db.get(Job, job_id)
        apps["escalation"].state.process_job(db, job)
        db.commit()
        assert job.status == "CANCELLED" and job.call_id is None


def test_legacy_sqlite_wal_is_read_without_writing_source(tmp_path):
    import sqlite3
    from scripts.migrate import read_legacy_calls

    path = tmp_path / "calls.sqlite3"
    with sqlite3.connect(path) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE calls(id TEXT PRIMARY KEY)")
        source.execute("INSERT INTO calls VALUES('from-wal')")
        source.commit()
        before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
        assert read_legacy_calls(path) == [{"id": "from-wal"}]
        after = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
        assert before == after
