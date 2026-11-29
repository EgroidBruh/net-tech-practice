"""Idempotent, additive migration. The legacy database and SQLite are read only."""

import json, os, sqlite3
from datetime import datetime, timezone, date
from pathlib import Path
from uuid import UUID, uuid5, NAMESPACE_URL
from zoneinfo import ZoneInfo
import psycopg
from psycopg import sql
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from application.tables import *
from application.common import Runtime

KINDS = ("users", "duty", "incidents", "escalation", "telephony")
SCHEDULE_ID = uuid5(NAMESPACE_URL, "duty:legacy-schedule")


def database_url(kind):
    legacy = make_url(os.environ["LEGACY_DATABASE_URL"])
    return legacy.set(
        username="duty_" + kind,
        password=os.environ.get("SERVICE_DB_PASSWORD", "service-dev-password"),
        database="duty_" + kind,
    ).render_as_string(hide_password=False)


def provision():
    url = make_url(os.environ["LEGACY_DATABASE_URL"])
    with psycopg.connect(
        host=url.host,
        port=url.port or 5432,
        user=url.username,
        password=url.password,
        dbname=url.database,
        autocommit=True,
    ) as connection:
        for kind in KINDS:
            name = "duty_" + kind
            if not connection.execute(
                "SELECT 1 FROM pg_roles WHERE rolname=%s", (name,)
            ).fetchone():
                connection.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(name),
                        sql.Literal(
                            os.environ.get(
                                "SERVICE_DB_PASSWORD", "service-dev-password"
                            )
                        ),
                    )
                )
            if not connection.execute(
                "SELECT 1 FROM pg_database WHERE datname=%s", (name,)
            ).fetchone():
                connection.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {}").format(
                        sql.Identifier(name), sql.Identifier(name)
                    )
                )
            connection.execute(
                sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(
                    sql.Identifier(name)
                )
            )
            connection.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(name), sql.Identifier(name)
                )
            )
    return {kind: Runtime(kind, database_url(kind)) for kind in KINDS}


def uuid(value):
    return UUID(str(value)) if value else None


def dt(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def read_legacy_calls(sqlite_path):
    """Read a stopped legacy database without creating SHM files on its volume."""
    import shutil
    import tempfile

    sqlite_path = Path(sqlite_path)
    if not sqlite_path.exists():
        return []
    with tempfile.TemporaryDirectory(prefix="duty-legacy-calls-") as folder:
        snapshot = Path(folder) / "calls.sqlite3"
        shutil.copyfile(sqlite_path, snapshot)
        wal = Path(str(sqlite_path) + "-wal")
        if wal.exists():
            shutil.copyfile(wal, str(snapshot) + "-wal")
        with sqlite3.connect(snapshot) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute("SELECT * FROM calls")]


def migrate():
    runtimes = provision()
    old = create_engine(os.environ["LEGACY_DATABASE_URL"])
    with old.connect() as connection:
        names = inspect(connection).get_table_names()

        def read(table):
            return (
                [
                    dict(r)
                    for r in connection.execute(
                        text("SELECT * FROM " + table)
                    ).mappings()
                ]
                if table in names
                else []
            )

        employees, shifts, defaults, incidents, events, notifications = [
            read(name)
            for name in (
                "employees",
                "shifts",
                "default_duty",
                "incidents",
                "incident_events",
                "notifications",
            )
        ]
    calls = read_legacy_calls(
        os.environ.get("LEGACY_CALL_DATABASE", "/legacy_calls/calls.sqlite3")
    )
    legacy_calls = {str(c["id"]): c for c in calls}
    for kind, runtime in runtimes.items():
        runtime.init()
        with runtime.sessions.begin() as db:
            db.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS migration_state (key VARCHAR(100) PRIMARY KEY, completed_at TIMESTAMP WITH TIME ZONE NOT NULL)"
                )
            )
            if db.scalar(text("SELECT key FROM migration_state WHERE key='legacy-v1'")):
                continue
            if kind == "users":
                for e in employees:
                    values = {
                        k: e.get(k)
                        for k in (
                            "first_name",
                            "last_name",
                            "middle_name",
                            "email",
                            "position",
                            "role",
                            "sip_extension",
                        )
                    }
                    row = Employee(
                        id=uuid(e["id"]),
                        **values,
                        status=e.get("status", "ACTIVE"),
                        created_at=dt(e["created_at"]),
                    )
                    db.add(row)
                    db.flush()
                    for contact_kind in ("work", "mobile"):
                        value = e.get(contact_kind + "_phone")
                        if value:
                            db.add(
                                Contact(
                                    employee_id=row.id,
                                    kind=contact_kind,
                                    phone_number=value,
                                    is_primary=contact_kind == "mobile",
                                )
                            )
            elif kind == "duty":
                zone = ZoneInfo(os.getenv("UI_TIMEZONE", "Asia/Yekaterinburg"))
                if shifts:
                    db.add(
                        Schedule(
                            id=SCHEDULE_ID,
                            title="Перенесенный график дежурств",
                            start_date=min(
                                dt(s["start_time"]).astimezone(zone).date()
                                for s in shifts
                            ),
                            end_date=max(
                                dt(s["end_time"]).astimezone(zone).date()
                                for s in shifts
                            ),
                        )
                    )
                    db.flush()
                for s in shifts:
                    db.add(
                        DutyShift(
                            id=uuid(s["id"]),
                            schedule_id=SCHEDULE_ID,
                            employee_id=uuid(s["employee_id"]),
                            start_time=dt(s["start_time"]),
                            end_time=dt(s["end_time"]),
                            role_type="PRIMARY",
                        )
                    )
                for d in defaults:
                    db.add(DefaultDuty(id=1, employee_id=uuid(d["employee_id"])))
            elif kind == "incidents":
                for i in incidents:
                    db.add(
                        Incident(
                            id=uuid(i["id"]),
                            **{
                                k: i.get(k)
                                for k in (
                                    "source",
                                    "error_code",
                                    "title",
                                    "description",
                                    "severity",
                                    "status",
                                )
                            },
                            created_at=dt(i["created_at"]),
                        )
                    )
                db.flush()
                for i in incidents:
                    db.add(
                        IncidentHistory(
                            incident_id=uuid(i["id"]),
                            status_from="NONE",
                            status_to=i["status"],
                            comment="Перенос из предыдущей версии. Ранее история изменений не велась.",
                            updated_at=dt(i["created_at"]),
                        )
                    )
                for e in events:
                    db.add(
                        IncidentEvent(
                            id=uuid(e["id"]),
                            incident_id=uuid(e["incident_id"]),
                            severity=e["severity"],
                            event_type=e["event_type"],
                            occurred_at=dt(e["occurred_at"]),
                        )
                    )
            elif kind == "telephony":
                for c in calls:
                    payload = json.loads(c["payload"])
                    finished = dt(c.get("finished_at"))
                    answered = dt(c.get("answered_at"))
                    confirmed = dt(c.get("confirmed_at"))
                    status = c["status"]
                    if not finished:
                        status = "CONFIRMED" if confirmed else "UNKNOWN"
                        finished = now()
                    # Old accepted payloads did not have an explicit ring timeout.
                    payload.setdefault("originate_timeout", 30)
                    db.add(
                        CallLog(
                            id=uuid(c["id"]),
                            incident_id=uuid(payload["incident_id"]),
                            employee_id=uuid(payload["employee_id"]),
                            phone_number=payload["phone_number"],
                            payload=payload,
                            status=status,
                            created_at=dt(c["created_at"]),
                            updated_at=dt(c["updated_at"]),
                            answered_at=answered,
                            confirmed_at=confirmed,
                            dtmf_digit=c.get("dtmf_digit"),
                            dtmf_confirmed=bool(confirmed),
                            finished_at=finished,
                            hangup_cause=c.get("hangup_cause"),
                            last_error=c.get("last_error"),
                            duration=max(0, int((finished - answered).total_seconds()))
                            if answered
                            else 0,
                        )
                    )
            elif kind == "escalation":
                incident_map = {str(i["id"]): i for i in incidents}
                for n in notifications:
                    i = incident_map[str(n["incident_id"])]
                    saved = legacy_calls.get(str(n["id"]))
                    pending = (
                        n.get("finished_at") is None
                        and n["status"] == "PENDING"
                        and not saved
                    )
                    payload = {
                        "id": str(n["id"]),
                        "incident_id": str(i["id"]),
                        "title": i["title"],
                        "description": i["description"],
                        "severity": i["severity"],
                        "policy_id": None,
                    }
                    job = Job(
                        id=uuid(n["id"]),
                        incident_id=uuid(i["id"]),
                        payload=payload,
                        status="PENDING"
                        if pending
                        else "CONFIRMED"
                        if n.get("confirmed_at")
                        else "FAILED",
                        created_at=dt(n["created_at"]),
                        finished_at=None
                        if pending
                        else dt(n.get("finished_at")) or now(),
                        last_error=n.get("last_error")
                        or (
                            None if pending else "Историческая запись предыдущей версии"
                        ),
                    )
                    db.add(job)
                    db.flush()
                    if not pending:
                        db.add(
                            EscalationLog(
                                job_id=job.id,
                                incident_id=job.incident_id,
                                level=2 if n.get("parent_id") else 1,
                                to_employee_id=uuid(n.get("employee_id")),
                                reason="LEGACY_IMPORT",
                                result=n["status"],
                                call_id=uuid(n["id"]) if saved else None,
                                created_at=dt(n["created_at"]),
                            )
                        )
            db.execute(
                text(
                    "INSERT INTO migration_state(key,completed_at) VALUES('legacy-v1',:time)"
                ),
                {"time": now()},
            )
        print(kind + ": schema and legacy data ready", flush=True)
    print("Legacy PostgreSQL and SQLite were not modified.", flush=True)


if __name__ == "__main__":
    migrate()
