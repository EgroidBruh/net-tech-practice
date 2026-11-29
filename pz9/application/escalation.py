import logging
from datetime import timedelta
from uuid import UUID, uuid4
from fastapi import HTTPException
from sqlalchemy import select, delete
from application.common import *
from application.tables import Policy, PolicyStep, Job, EscalationLog, now
from application.schemas import PolicyData, JobRequest

log = logging.getLogger(__name__)


def build(runtime):
    def policy_view(db, row):
        result = row_dict(row)
        result["employee_ids"] = [
            str(s.employee_id)
            for s in db.scalars(
                select(PolicyStep)
                .where(PolicyStep.policy_id == row.id)
                .order_by(PolicyStep.level)
            )
        ]
        return result

    def fail_configuration(db, job, message):
        job.status = "FAILED"
        job.last_error = message
        job.finished_at = now()
        db.add(
            EscalationLog(
                job_id=job.id,
                incident_id=job.incident_id,
                level=1,
                reason="CONFIGURATION_ERROR",
                result="FAILED",
            )
        )
        alert("job:" + str(job.id), "Инцидент " + str(job.incident_id) + ": " + message)

    def choose_targets(db, job):
        selected = (
            db.get(Policy, UUID(job.payload["policy_id"]))
            if job.payload.get("policy_id")
            else db.scalar(select(Policy).where(Policy.is_default == True))
        )
        if job.payload.get("policy_id") and selected is None:
            fail_configuration(db, job, "Выбранное правило эскалации удалено")
            return
        if selected:
            policy = policy_view(db, selected)
        else:
            policy = {
                "timeout_seconds": 30,
                "max_retry_count": 0,
                "retry_delay_seconds": 5,
                "employee_ids": [],
                "name": "Дежурный и резерв",
            }
        targets = remote("duty", "GET", "/duty/responders")
        # The current duty is always primary. Explicit policy entries replace
        # the automatic SECONDARY/default tail, and form the configured chain.
        if policy["employee_ids"]:
            targets = targets[:1]
            for employee_id in policy["employee_ids"]:
                try:
                    e = remote("users", "GET", f"/employees/{employee_id}")
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    fail_configuration(db, job, "Сотрудник из правила эскалации удален")
                    return
                targets.append(
                    {
                        "employee_id": e["id"],
                        "name": e["last_name"] + " " + e["first_name"],
                        "phone_number": e["phone_number"],
                        "sip_extension": e["sip_extension"],
                        "source": "policy",
                    }
                )
        unique = []
        for target in targets:
            if target["employee_id"] not in {t["employee_id"] for t in unique}:
                unique.append(target)
        job.targets = unique
        job.policy = policy
        job.status = "RUNNING"
        if not unique:
            job.status = "FAILED"
            job.last_error = "Нет ответственного сотрудника"
            job.finished_at = now()
            db.add(
                EscalationLog(
                    job_id=job.id,
                    incident_id=job.incident_id,
                    level=1,
                    reason="NO_RESPONSIBLE",
                    result="FAILED",
                )
            )
            alert(
                "job:" + str(job.id),
                "Обзвон не начат: нет дежурного для инцидента " + str(job.incident_id),
            )

    def finish_attempt(db, job, outcome):
        entries = (
            db.scalars(
                select(EscalationLog).where(EscalationLog.call_id == job.call_id)
            ).all()
            if job.call_id
            else []
        )
        for entry in entries:
            entry.result = outcome
        if outcome == "CONFIRMED":
            job.status = "CONFIRMED"
            job.finished_at = now()
            return
        if job.attempt < job.policy["max_retry_count"]:
            job.attempt += 1
            job.call_id = None
            job.next_attempt_at = now() + timedelta(
                seconds=job.policy["retry_delay_seconds"]
            )
            return
        previous = job.targets[job.target_index]["employee_id"]
        job.target_index += 1
        job.attempt = 0
        job.call_id = None
        job.next_attempt_at = now()
        if job.target_index >= len(job.targets):
            job.status = "FAILED"
            job.last_error = "Цепочка исчерпана: " + outcome
            job.finished_at = now()
            db.add(
                EscalationLog(
                    job_id=job.id,
                    incident_id=job.incident_id,
                    level=job.target_index + 1,
                    from_employee_id=UUID(previous),
                    reason="CHAIN_EXHAUSTED",
                    result="FAILED",
                )
            )
            alert(
                "job:" + str(job.id),
                "Инцидент "
                + str(job.incident_id)
                + ": цепочка обзвона исчерпана без DTMF-подтверждения",
            )
        else:
            db.add(
                EscalationLog(
                    job_id=job.id,
                    incident_id=job.incident_id,
                    level=job.target_index + 1,
                    from_employee_id=UUID(previous),
                    to_employee_id=UUID(job.targets[job.target_index]["employee_id"]),
                    reason=outcome,
                )
            )

    def process(db, job):
        incident = remote("incidents", "GET", f"/incidents/{job.incident_id}")
        if incident["status"] in ("RESOLVED", "CLOSED"):
            if job.call_id:
                try:
                    remote("telephony", "POST", f"/calls/{job.call_id}/cancel", {})
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
            job.status = "CANCELLED"
            job.finished_at = now()
            return
        if job.status == "PENDING":
            choose_targets(db, job)
        if job.finished_at:
            return
        if not job.call_id:
            job.call_id = uuid4()
            target = job.targets[job.target_index]
            db.add(
                EscalationLog(
                    job_id=job.id,
                    incident_id=job.incident_id,
                    level=job.target_index + 1,
                    to_employee_id=UUID(target["employee_id"]),
                    reason="RETRY" if job.attempt else "CALL_REQUESTED",
                    call_id=job.call_id,
                )
            )
            # Persist the call ID before HTTP. A lost reply reuses this ID.
            commit(db)
        target = job.targets[job.target_index]
        # Snapshot destination for the complete attempt, including HTTP retries.
        payload = {
            **job.payload,
            "id": str(job.call_id),
            "employee_id": target["employee_id"],
            "employee_name": target["name"],
            "phone_number": target["phone_number"],
            "sip_extension": target["sip_extension"],
            "originate_timeout": job.policy["timeout_seconds"],
        }
        payload.pop("policy_id", None)
        try:
            call = remote("telephony", "GET", f"/calls/{job.call_id}")
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            try:
                employee = remote("users", "GET", f"/employees/{target['employee_id']}")
            except HTTPException as missing:
                if missing.status_code != 404:
                    raise
                employee = None
            if (
                not employee
                or employee["status"] != "ACTIVE"
                or not employee["sip_extension"]
            ):
                job.last_error = (
                    "Адресат удален, заблокирован или SIP-номер отсутствует"
                )
                finish_attempt(db, job, "UNAVAILABLE")
                return
            call = remote("telephony", "POST", "/calls", payload)
        job.last_error = call.get("last_error")
        if call.get("finished_at"):
            finish_attempt(db, job, call["status"])
        else:
            job.next_attempt_at = now() + timedelta(seconds=1)

    def worker(stop):
        while not stop.is_set():
            try:
                with runtime.sessions() as db:
                    ids = list(
                        db.scalars(
                            select(Job.id)
                            .where(
                                Job.finished_at.is_(None), Job.next_attempt_at <= now()
                            )
                            .order_by(Job.created_at)
                            .limit(30)
                        )
                    )
                for job_id in ids:
                    with runtime.sessions() as db:
                        job = db.scalar(
                            select(Job)
                            .where(
                                Job.id == job_id,
                                Job.finished_at.is_(None),
                                Job.next_attempt_at <= now(),
                            )
                            .with_for_update(skip_locked=True)
                        )
                        if not job:
                            continue
                        try:
                            process(db, job)
                        except HTTPException as exc:
                            job.last_error = str(exc.detail)
                            job.next_attempt_at = now() + timedelta(seconds=5)
                        commit(db)
            except Exception:
                log.exception("Escalation worker failed")
            stop.wait(1)

    app = service_app(runtime, "Escalation Service", worker=worker)
    app.state.process_job = process

    @app.get("/policies")
    def policies(db=Depends(runtime.db)):
        return [
            policy_view(db, p) for p in db.scalars(select(Policy).order_by(Policy.name))
        ]

    @app.get("/policies/{policy_id}")
    def policy(policy_id: UUID, db=Depends(runtime.db)):
        return policy_view(db, get_or_404(db, Policy, policy_id))

    def save_policy(db, row, data):
        lock(db, 4001)
        for employee_id in data.employee_ids:
            e = remote("users", "GET", f"/employees/{employee_id}")
            if e["status"] != "ACTIVE" or not e["sip_extension"]:
                raise HTTPException(
                    422,
                    "В цепочку можно включать только активных сотрудников с SIP-номером",
                )
        if data.is_default:
            for p in db.scalars(select(Policy).where(Policy.is_default == True)):
                p.is_default = False
        for k, v in data.model_dump(exclude={"employee_ids"}).items():
            setattr(row, k, v)
        db.add(row)
        db.flush()
        db.execute(delete(PolicyStep).where(PolicyStep.policy_id == row.id))
        for i, employee_id in enumerate(data.employee_ids):
            db.add(PolicyStep(policy_id=row.id, level=i + 2, employee_id=employee_id))
        commit(db)
        return policy_view(db, row)

    @app.post("/policies", status_code=201)
    def create_policy(data: PolicyData, db=Depends(runtime.db)):
        return save_policy(db, Policy(), data)

    @app.put("/policies/{policy_id}")
    def update_policy(policy_id: UUID, data: PolicyData, db=Depends(runtime.db)):
        return save_policy(db, get_or_404(db, Policy, policy_id), data)

    @app.delete("/policies/{policy_id}", status_code=204)
    def delete_policy(policy_id: UUID, db=Depends(runtime.db)):
        row = get_or_404(db, Policy, policy_id)
        db.execute(delete(PolicyStep).where(PolicyStep.policy_id == row.id))
        db.delete(row)
        commit(db)

    @app.get("/policies/references/employee/{employee_id}")
    def refs(employee_id: UUID, db=Depends(runtime.db)):
        return {
            "in_use": bool(
                db.scalar(
                    select(PolicyStep.id).where(PolicyStep.employee_id == employee_id)
                )
            )
        }

    @app.post("/jobs", status_code=202)
    def submit(data: JobRequest, db=Depends(runtime.db)):
        lock(db, 4002)
        row = db.get(Job, data.id)
        if row:
            if row.payload != data.model_dump(mode="json"):
                raise HTTPException(409, "Ключ идемпотентности занят другим запросом")
        else:
            row = Job(
                id=data.id,
                incident_id=data.incident_id,
                payload=data.model_dump(mode="json"),
            )
            db.add(row)
            commit(db)
        return row_dict(row)

    @app.get("/jobs")
    def jobs(incident_id: UUID | None = None, db=Depends(runtime.db)):
        query = select(Job).order_by(Job.created_at)
        if incident_id:
            query = query.where(Job.incident_id == incident_id)
        return [row_dict(r) for r in db.scalars(query)]

    @app.get("/escalation/logs")
    def logs(incident_id: UUID | None = None, db=Depends(runtime.db)):
        query = select(EscalationLog).order_by(EscalationLog.created_at)
        if incident_id:
            query = query.where(EscalationLog.incident_id == incident_id)
        return [row_dict(r) for r in db.scalars(query)]

    return app
