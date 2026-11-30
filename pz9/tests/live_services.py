"""Run in a disposable stack only: python /tmp/tests/live_services.py."""

import json, time, urllib.request
from datetime import datetime, timedelta, timezone
from live_sip import Operator

BASE = "http://localhost:8000"


def request(method, path, data=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response) if response.status != 204 else None


login = request(
    "POST",
    "/auth/login",
    {"email": "admin@example.org", "password": "admin-change-me-2026"},
)
token = login["access_token"]


def api(method, path, data=None):
    return request(method, path, data, token)


people = []
for n in (1100, 1101, 1102):
    people.append(
        api(
            "POST",
            "/employees",
            {
                "first_name": "SIP",
                "last_name": str(n),
                "email": f"probe{n}@example.org",
                "position": "Test",
                "role": "SHIFT_LEAD",
                "work_phone": f"+7343000{n}",
                "mobile_phone": f"+7900000{n}",
                "sip_extension": str(n),
                "password": "test-password-123",
            },
        )
    )
now = datetime.now(timezone.utc)
schedule = api(
    "POST",
    "/schedules",
    {
        "title": "Live test",
        "start_date": (now - timedelta(days=1)).date().isoformat(),
        "end_date": (now + timedelta(days=1)).date().isoformat(),
    },
)
api(
    "POST",
    "/duty/shifts",
    {
        "schedule_id": schedule["id"],
        "employee_id": people[0]["id"],
        "role_type": "PRIMARY",
        "start_time": (now - timedelta(hours=1)).isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    },
)
api("PUT", "/duty/default", {"employee_id": people[1]["id"]})
policy = api(
    "POST",
    "/policies",
    {
        "name": "Live retries",
        "timeout_seconds": 2,
        "max_retry_count": 1,
        "retry_delay_seconds": 1,
        "is_default": True,
        "employee_ids": [people[1]["id"], people[2]["id"]],
    },
)
time.sleep(3)
operators = [Operator(str(n)) for n in (1100, 1101, 1102)]
for op in operators:
    op.register()
try:
    for mode, expected in [
        ("confirm", ["CONFIRMED"]),
        ("busy", ["BUSY", "BUSY", "CONFIRMED"]),
        ("answer", ["UNCONFIRMED", "UNCONFIRMED", "CONFIRMED"]),
        ("no-answer", ["NO_ANSWER", "NO_ANSWER", "CONFIRMED"]),
    ]:
        operators[0].mode = mode
        incident = api(
            "POST",
            "/incidents",
            {
                "source": "live",
                "error_code": mode,
                "title": "Live " + mode,
                "description": None,
                "severity": "CRITICAL",
            },
        )
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            jobs = api("GET", f"/jobs?incident_id={incident['id']}")
            if jobs and jobs[0]["finished_at"]:
                break
            time.sleep(0.5)
        calls = api("GET", f"/incidents/{incident['id']}/calls")
        assert [c["status"] for c in calls] == expected, calls
        assert calls[-1]["dtmf_confirmed"] and calls[-1]["dtmf_digit"] == "#", calls
        assert jobs[0]["status"] == "CONFIRMED", jobs
        api(
            "PATCH",
            f"/incidents/{incident['id']}",
            {"status": "IN_PROGRESS", "comment": "Обрабатываю инцидент"},
        )
        history = api("GET", f"/incidents/{incident['id']}/history")
        assert (
            history[-1]["employee_id"] == login["user"]["id"]
            and history[-1]["status_from"] == "OPEN"
        )
        print(mode, "->", expected, flush=True)
    # Explicit chain can advance through more than one reserve.
    operators[0].mode = "busy"
    operators[1].mode = "busy"
    incident = api(
        "POST",
        "/incidents",
        {
            "source": "live",
            "error_code": "chain",
            "title": "Multi-level",
            "severity": "CRITICAL",
        },
    )
    deadline = time.monotonic() + 70
    while time.monotonic() < deadline:
        jobs = api("GET", f"/jobs?incident_id={incident['id']}")
        if jobs and jobs[0]["finished_at"]:
            break
        time.sleep(0.5)
    calls = api("GET", f"/incidents/{incident['id']}/calls")
    assert [c["status"] for c in calls] == [
        "BUSY",
        "BUSY",
        "BUSY",
        "BUSY",
        "CONFIRMED",
    ], calls
    assert calls[-1]["sip_extension"] == "1102"
    print("multi-level chain -> 1102 CONFIRMED", flush=True)
    assert sum(op.audio_packets for op in operators) > 0, "No playback RTP received"
    print(
        "Live SIP, playback audio, DTMF, PostgreSQL logs, retries and history passed",
        flush=True,
    )
finally:
    for op in operators:
        op.close()
