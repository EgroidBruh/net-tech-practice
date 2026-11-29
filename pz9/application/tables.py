from datetime import date, datetime, timezone
from uuid import UUID, uuid4
from sqlalchemy import String, ForeignKey, CheckConstraint, Text, JSON
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import Date, DateTime
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return value.astimezone(timezone.utc) if value else None

    def process_result_value(self, value, dialect):
        return (
            value.replace(tzinfo=timezone.utc)
            if value and value.tzinfo is None
            else value
        )


def now():
    return datetime.now(timezone.utc)


class UsersBase(DeclarativeBase):
    pass


class DutyBase(DeclarativeBase):
    pass


class IncidentsBase(DeclarativeBase):
    pass


class EscalationBase(DeclarativeBase):
    pass


class CallsBase(DeclarativeBase):
    pass


class Employee(UsersBase):
    __tablename__ = "employees"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    middle_name: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    position: Mapped[str] = mapped_column(String(150))
    role: Mapped[str] = mapped_column(String(20), default="SPECIALIST")
    status: Mapped[str] = mapped_column(String(30), default="ACTIVE")
    sip_extension: Mapped[str | None] = mapped_column(String(10), unique=True)
    password_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)
    __table_args__ = (CheckConstraint("status IN ('ACTIVE','BLOCKED')"),)


class Contact(UsersBase):
    __tablename__ = "contacts"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    employee_id: Mapped[UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), index=True
    )
    phone_number: Mapped[str] = mapped_column(String(20), unique=True)
    kind: Mapped[str] = mapped_column(String(20))
    is_primary: Mapped[bool] = mapped_column(default=False)


class LoginSession(UsersBase):
    __tablename__ = "sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    employee_id: Mapped[UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE")
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AdminAlert(UsersBase):
    __tablename__ = "admin_alerts"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    dedup_key: Mapped[str] = mapped_column(String(200), unique=True)
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class Schedule(DutyBase):
    __tablename__ = "schedules"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    title: Mapped[str] = mapped_column(String(150))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)


class DutyShift(DutyBase):
    __tablename__ = "duty_shifts"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    schedule_id: Mapped[UUID] = mapped_column(ForeignKey("schedules.id"), index=True)
    employee_id: Mapped[UUID] = mapped_column(index=True)
    start_time: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    end_time: Mapped[datetime] = mapped_column(UTCDateTime())
    role_type: Mapped[str] = mapped_column(String(50), default="PRIMARY")
    __table_args__ = (
        CheckConstraint("end_time > start_time"),
        CheckConstraint("role_type IN ('PRIMARY','SECONDARY')"),
    )


class DefaultDuty(DutyBase):
    __tablename__ = "default_duty"
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    employee_id: Mapped[UUID] = mapped_column()


class Incident(IncidentsBase):
    __tablename__ = "incidents"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source: Mapped[str] = mapped_column(String(100))
    error_code: Mapped[str] = mapped_column(String(100))
    severity: Mapped[str] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30), default="OPEN")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)


class IncidentHistory(IncidentsBase):
    __tablename__ = "incident_history"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    incident_id: Mapped[UUID] = mapped_column(ForeignKey("incidents.id"), index=True)
    employee_id: Mapped[UUID | None] = mapped_column()
    status_from: Mapped[str] = mapped_column(String(30))
    status_to: Mapped[str] = mapped_column(String(30))
    comment: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)


class IncidentEvent(IncidentsBase):
    __tablename__ = "incident_events"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    incident_id: Mapped[UUID] = mapped_column(ForeignKey("incidents.id"), index=True)
    event_type: Mapped[str] = mapped_column(String(50), default="IncidentCreatedEvent")
    severity: Mapped[str] = mapped_column(String(30))
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)


class Outbox(IncidentsBase):
    __tablename__ = "outbox"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    incident_id: Mapped[UUID] = mapped_column(ForeignKey("incidents.id"), index=True)
    policy_id: Mapped[UUID | None] = mapped_column()
    dispatched: Mapped[bool] = mapped_column(default=False, index=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)


class Policy(EscalationBase):
    __tablename__ = "escalation_policies"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100))
    timeout_seconds: Mapped[int] = mapped_column(default=30)
    max_retry_count: Mapped[int] = mapped_column(default=1)
    retry_delay_seconds: Mapped[int] = mapped_column(default=5)
    is_default: Mapped[bool] = mapped_column(default=False)


class PolicyStep(EscalationBase):
    __tablename__ = "escalation_steps"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    policy_id: Mapped[UUID] = mapped_column(
        ForeignKey("escalation_policies.id"), index=True
    )
    level: Mapped[int] = mapped_column()
    employee_id: Mapped[UUID] = mapped_column()


class Job(EscalationBase):
    __tablename__ = "notification_jobs"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    incident_id: Mapped[UUID] = mapped_column(index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    targets: Mapped[list] = mapped_column(JSON, default=list)
    policy: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(30), default="PENDING", index=True)
    target_index: Mapped[int] = mapped_column(default=0)
    attempt: Mapped[int] = mapped_column(default=0)
    call_id: Mapped[UUID | None] = mapped_column()
    next_attempt_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class EscalationLog(EscalationBase):
    __tablename__ = "escalation_logs"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    incident_id: Mapped[UUID] = mapped_column(index=True)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("notification_jobs.id"), index=True)
    level: Mapped[int] = mapped_column()
    from_employee_id: Mapped[UUID | None] = mapped_column()
    to_employee_id: Mapped[UUID | None] = mapped_column()
    reason: Mapped[str] = mapped_column(String(100))
    result: Mapped[str | None] = mapped_column(String(30))
    call_id: Mapped[UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)


class CallLog(CallsBase):
    __tablename__ = "call_logs"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    incident_id: Mapped[UUID] = mapped_column(index=True)
    employee_id: Mapped[UUID] = mapped_column()
    phone_number: Mapped[str] = mapped_column(String(20))
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(
        "call_status", String(40), default="QUEUED", index=True
    )
    dtmf_confirmed: Mapped[bool] = mapped_column(default=False)
    duration: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=now)
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    dtmf_digit: Mapped[str | None] = mapped_column(String(1))
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    hangup_cause: Mapped[str | None] = mapped_column(String(100))
    last_error: Mapped[str | None] = mapped_column(Text)


BASES = {
    "users": UsersBase,
    "duty": DutyBase,
    "incidents": IncidentsBase,
    "escalation": EscalationBase,
    "telephony": CallsBase,
}
