"""Idempotency / source-preservation check on a disposable PostgreSQL cluster."""

import os
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from scripts.migrate import migrate, database_url
from application.tables import Employee, Contact, DutyShift, Incident, IncidentHistory

source = create_engine(os.environ["LEGACY_DATABASE_URL"])
uid = uuid4()
sid = uuid4()
iid = uuid4()
now = datetime.now(timezone.utc)
with source.begin() as c:
    c.execute(
        text(
            "CREATE TABLE employees(id UUID PRIMARY KEY,first_name TEXT,last_name TEXT,middle_name TEXT,email TEXT,position TEXT,role TEXT,sip_extension TEXT,work_phone TEXT,mobile_phone TEXT,created_at TIMESTAMPTZ)"
        )
    )
    c.execute(
        text(
            "CREATE TABLE shifts(id UUID PRIMARY KEY,employee_id UUID,start_time TIMESTAMPTZ,end_time TIMESTAMPTZ)"
        )
    )
    c.execute(
        text(
            "CREATE TABLE incidents(id UUID PRIMARY KEY,source TEXT,error_code TEXT,title TEXT,description TEXT,severity TEXT,status TEXT,created_at TIMESTAMPTZ)"
        )
    )
    c.execute(
        text(
            "INSERT INTO employees VALUES(:id,'Legacy','Person',NULL,'legacy@example.org','Test','SHIFT_LEAD','1200','+73431200001','+79001200001',:time)"
        ),
        {"id": uid, "time": now},
    )
    c.execute(
        text("INSERT INTO shifts VALUES(:id,:employee,:start,:end)"),
        {
            "id": sid,
            "employee": uid,
            "start": now - timedelta(days=5),
            "end": now - timedelta(days=4),
        },
    )
    c.execute(
        text(
            "INSERT INTO incidents VALUES(:id,'legacy','1','Old incident',NULL,'INFO','RESOLVED',:time)"
        ),
        {"id": iid, "time": now},
    )
for kind in ("users", "duty", "incidents", "escalation", "telephony"):
    engine = create_engine(database_url(kind))
    with engine.begin() as c:
        c.execute(text("DELETE FROM migration_state WHERE key='legacy-v1'"))
migrate()
migrate()
with Session(create_engine(database_url("users"))) as db:
    assert db.get(Employee, uid).email == "legacy@example.org"
    assert db.query(Contact).filter_by(employee_id=uid).count() == 2
with Session(create_engine(database_url("duty"))) as db:
    assert db.get(DutyShift, sid).employee_id == uid
with Session(create_engine(database_url("incidents"))) as db:
    assert db.get(Incident, iid).status == "RESOLVED"
    assert db.query(IncidentHistory).filter_by(incident_id=iid).count() == 1
with source.connect() as c:
    assert c.scalar(text("SELECT count(*) FROM employees")) == 1
print(
    "Legacy migration passed twice: IDs, contacts, shifts and incident history preserved; source unchanged",
    flush=True,
)
