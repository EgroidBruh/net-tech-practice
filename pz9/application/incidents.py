import logging
from uuid import UUID
from fastapi import Header, HTTPException
from sqlalchemy import select, delete
from application.common import *
from application.tables import Incident, IncidentHistory, IncidentEvent, Outbox, now
from application.schemas import IncidentData, IncidentEdit

log = logging.getLogger(__name__)


def build(runtime):
    def dispatch(stop):
        while not stop.is_set():
            try:
                with runtime.sessions() as db:
                    rows = db.scalars(
                        select(Outbox)
                        .where(Outbox.dispatched == False)
                        .order_by(Outbox.created_at)
                        .limit(20)
                        .with_for_update(skip_locked=True)
                    ).all()
                    for row in rows:
                        incident = db.get(Incident, row.incident_id)
                        if incident.status in ("RESOLVED", "CLOSED"):
                            row.dispatched = True
                            continue
                        try:
                            remote(
                                "escalation",
                                "POST",
                                "/jobs",
                                {
                                    "id": str(row.id),
                                    "incident_id": str(incident.id),
                                    "title": incident.title,
                                    "description": incident.description,
                                    "severity": incident.severity,
                                    "policy_id": str(row.policy_id)
                                    if row.policy_id
                                    else None,
                                },
                            )
                            row.dispatched = True
                            row.last_error = None
                        except HTTPException as exc:
                            row.last_error = str(exc.detail)
                    commit(db)
            except Exception:
                log.exception("Incident outbox dispatch failed")
            stop.wait(1)

    app = service_app(runtime, "Incident Monitoring Service", worker=dispatch)

    def history(db, row, actor, previous, comment):
        db.add(
            IncidentHistory(
                incident_id=row.id,
                employee_id=UUID(actor) if actor else None,
                status_from=previous,
                status_to=row.status,
                comment=comment,
            )
        )

    @app.post("/incidents", status_code=201)
    def create(
        data: IncidentData, x_actor_id: str = Header(default=""), db=Depends(runtime.db)
    ):
        if data.policy_id:
            remote("escalation", "GET", f"/policies/{data.policy_id}")
        row = Incident(**data.model_dump(exclude={"policy_id"}))
        db.add(row)
        db.flush()
        row.status = "OPEN"
        history(db, row, x_actor_id, "NONE", "Инцидент зарегистрирован")
        db.add(IncidentEvent(incident_id=row.id, severity=row.severity))
        if row.severity == "CRITICAL":
            db.add(Outbox(incident_id=row.id, policy_id=data.policy_id))
        commit(db)
        return row_dict(row)

    @app.get("/incidents")
    def list_incidents(db=Depends(runtime.db)):
        return [
            row_dict(r)
            for r in db.scalars(select(Incident).order_by(Incident.created_at.desc()))
        ]

    @app.get("/incidents/{incident_id}")
    def incident(incident_id: UUID, db=Depends(runtime.db)):
        return row_dict(get_or_404(db, Incident, incident_id))

    @app.patch("/incidents/{incident_id}")
    def patch(
        incident_id: UUID,
        data: IncidentEdit,
        x_actor_id: str = Header(default=""),
        db=Depends(runtime.db),
    ):
        row = db.scalar(
            select(Incident).where(Incident.id == incident_id).with_for_update()
        )
        if not row:
            raise HTTPException(404, "Инцидент не найден")
        old_status, old_severity = row.status, row.severity
        values = data.model_dump(exclude_unset=True, exclude={"comment"})
        if any(v is None for k, v in values.items() if k != "description"):
            raise HTTPException(422, "Обязательные поля не могут быть null")
        if not values and not (data.comment or "").strip():
            raise HTTPException(422, "Укажите изменение или комментарий")
        for k, v in values.items():
            setattr(row, k, v)
        summary = data.comment or ("Изменены поля: " + ", ".join(values))
        history(db, row, x_actor_id, old_status, summary)
        if (
            old_severity != "CRITICAL"
            and row.severity == "CRITICAL"
            and row.status not in ("RESOLVED", "CLOSED")
        ):
            db.add(Outbox(incident_id=row.id))
        commit(db)
        return row_dict(row)

    @app.get("/incidents/{incident_id}/history")
    def get_history(incident_id: UUID, db=Depends(runtime.db)):
        get_or_404(db, Incident, incident_id)
        return [
            row_dict(r)
            for r in db.scalars(
                select(IncidentHistory)
                .where(IncidentHistory.incident_id == incident_id)
                .order_by(IncidentHistory.updated_at)
            )
        ]

    @app.get("/incidents/{incident_id}/events")
    def events(incident_id: UUID, db=Depends(runtime.db)):
        get_or_404(db, Incident, incident_id)
        return [
            row_dict(r)
            for r in db.scalars(
                select(IncidentEvent)
                .where(IncidentEvent.incident_id == incident_id)
                .order_by(IncidentEvent.occurred_at)
            )
        ]

    @app.get("/incidents/{incident_id}/delivery")
    def delivery(incident_id: UUID, db=Depends(runtime.db)):
        get_or_404(db, Incident, incident_id)
        return [
            row_dict(r)
            for r in db.scalars(
                select(Outbox)
                .where(Outbox.incident_id == incident_id)
                .order_by(Outbox.created_at)
            )
        ]

    @app.post("/incidents/{incident_id}/calls", status_code=201)
    def retry(
        incident_id: UUID, x_actor_id: str = Header(default=""), db=Depends(runtime.db)
    ):
        lock(db, 3001)
        row = get_or_404(db, Incident, incident_id)
        if row.status in ("RESOLVED", "CLOSED"):
            raise HTTPException(409, "Закрытый или решенный инцидент не обзванивается")
        jobs = remote("escalation", "GET", f"/jobs?incident_id={incident_id}")
        if any(j["finished_at"] is None for j in jobs) or db.scalar(
            select(Outbox.id).where(
                Outbox.incident_id == incident_id, Outbox.dispatched == False
            )
        ):
            raise HTTPException(409, "Оповещение уже выполняется")
        task = Outbox(incident_id=row.id)
        db.add(task)
        history(db, row, x_actor_id, row.status, "Запрошен повторный обзвон")
        commit(db)
        return row_dict(task)

    @app.delete("/incidents/{incident_id}", status_code=204)
    def remove(incident_id: UUID, db=Depends(runtime.db)):
        row = get_or_404(db, Incident, incident_id)
        if db.scalar(select(Outbox.id).where(Outbox.incident_id == incident_id)):
            raise HTTPException(
                409,
                "Инцидент с журналом обзвона сохраняется для аудита; используйте CLOSED",
            )
        db.execute(
            delete(IncidentHistory).where(IncidentHistory.incident_id == incident_id)
        )
        db.execute(
            delete(IncidentEvent).where(IncidentEvent.incident_id == incident_id)
        )
        db.delete(row)
        commit(db)

    return app
