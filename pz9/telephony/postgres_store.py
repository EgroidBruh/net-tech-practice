from datetime import datetime
from uuid import UUID
from sqlalchemy import select
from application.common import Runtime, row_dict
from application.tables import CallLog, now
from telephony.store import CallConflict


class PostgresCallStore:
    def __init__(self, url):
        self.runtime = Runtime("telephony", url)

    def initialize(self):
        self.runtime.init()

    def decode(self, row):
        if row is None:
            return None
        result = {**row.payload, **row_dict(row)}
        result.pop("payload", None)
        return result

    def get(self, call_id):
        with self.runtime.sessions() as db:
            return self.decode(db.get(CallLog, UUID(str(call_id))))

    def list(self, incident_id=None):
        with self.runtime.sessions() as db:
            query = select(CallLog).order_by(CallLog.created_at)
            if incident_id:
                query = query.where(CallLog.incident_id == UUID(str(incident_id)))
            return [self.decode(r) for r in db.scalars(query)]

    def create(self, request):
        from application.common import lock

        payload = request.model_dump(mode="json")
        with self.runtime.sessions() as db:
            lock(db, 5001)
            row = db.get(CallLog, request.id)
            if row:
                if row.payload != payload:
                    raise CallConflict("Этот id использован для другого запроса")
            else:
                row = CallLog(
                    id=request.id,
                    incident_id=request.incident_id,
                    employee_id=request.employee_id,
                    phone_number=request.phone_number,
                    payload=payload,
                )
                db.add(row)
                db.commit()
            return self.decode(row)

    def update(self, call_id, **values):
        if not values.keys() <= {
            "status",
            "answered_at",
            "finished_at",
            "hangup_cause",
            "last_error",
            "confirmed_at",
            "dtmf_digit",
        }:
            raise ValueError("Unexpected call fields")
        with self.runtime.sessions() as db:
            row = db.get(CallLog, UUID(str(call_id)))
            for k, v in values.items():
                if k.endswith("_at") and isinstance(v, str):
                    v = datetime.fromisoformat(v)
                setattr(row, k, v)
            row.updated_at = now()
            row.dtmf_confirmed = row.confirmed_at is not None
            if row.answered_at and row.finished_at:
                row.duration = max(
                    0, int((row.finished_at - row.answered_at).total_seconds())
                )
            db.commit()

    def claim(self):
        with self.runtime.sessions() as db:
            row = db.scalar(
                select(CallLog)
                .where(CallLog.status == "QUEUED")
                .order_by(CallLog.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if not row:
                return None
            row.status = "DIALING"
            row.updated_at = now()
            db.commit()
            return self.decode(row)

    def recover(self):
        with self.runtime.sessions() as db:
            for row in db.scalars(
                select(CallLog).where(
                    CallLog.status.in_(["DIALING", "RINGING", "ANSWERED", "CONFIRMED"]),
                    CallLog.finished_at.is_(None),
                )
            ):
                row.status = "CONFIRMED" if row.confirmed_at else "UNKNOWN"
                row.finished_at = now()
                row.updated_at = now()
                row.last_error = "Телефонный сервис перезапущен во время звонка"
                if row.answered_at:
                    row.duration = max(
                        0, int((row.finished_at - row.answered_at).total_seconds())
                    )
            db.commit()
