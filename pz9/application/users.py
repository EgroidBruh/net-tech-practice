import hashlib, hmac, os, secrets
from datetime import timedelta
from uuid import UUID
from fastapi import Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, delete, or_
from application.common import *
from application.tables import Employee, Contact, LoginSession, AdminAlert, now
from application.schemas import UserCreate, UserPatch, Login, PasswordChange


def password_hash(password):
    salt = secrets.token_hex(16)
    return (
        salt
        + ":"
        + hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 600000).hex()
    )


def password_valid(password, value):
    if not value:
        return False
    salt, digest = value.split(":", 1)
    return hmac.compare_digest(
        hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 600000).hex(),
        digest,
    )


def employee_view(db, row):
    result = row_dict(row)
    result.pop("password_hash")
    contacts = [
        row_dict(c)
        for c in db.scalars(select(Contact).where(Contact.employee_id == row.id))
    ]
    result["contacts"] = contacts
    for kind in ("work", "mobile"):
        result[kind + "_phone"] = next(
            (c["phone_number"] for c in contacts if c["kind"] == kind), ""
        )
    result["phone_number"] = next(
        (c["phone_number"] for c in contacts if c["is_primary"]), result["mobile_phone"]
    )
    result["has_password"] = bool(row.password_hash)
    return result


def build(runtime):
    def bootstrap():
        with runtime.sessions() as db:
            lock(db, 1001)
            if db.scalar(
                select(Employee.id).where(
                    Employee.role == "ADMIN",
                    Employee.password_hash.is_not(None),
                    Employee.status == "ACTIVE",
                )
            ):
                return
            email = os.getenv("ADMIN_EMAIL", "admin@example.org")
            row = db.scalar(select(Employee).where(Employee.email == email))
            if row is None:
                row = Employee(
                    first_name="Администратор",
                    last_name="Системы",
                    email=email,
                    position="Администратор",
                    role="ADMIN",
                    status="ACTIVE",
                )
                db.add(row)
            row.password_hash = password_hash(
                os.getenv("ADMIN_PASSWORD", "admin-change-me-2026")
            )
            row.role = "ADMIN"
            row.status = "ACTIVE"
            commit(db)

    app = service_app(runtime, "User Service", startup=bootstrap)

    def save_contacts(db, row, data, primary="mobile"):
        for kind in ("work", "mobile"):
            value = getattr(data, kind + "_phone")
            contact = db.scalar(
                select(Contact).where(
                    Contact.employee_id == row.id, Contact.kind == kind
                )
            )
            if not contact:
                contact = Contact(
                    employee_id=row.id, kind=kind, is_primary=kind == "mobile"
                )
                db.add(contact)
            contact.phone_number = value
            contact.is_primary = kind == primary

    @app.get("/employees")
    def employees(db=Depends(runtime.db)):
        return [
            employee_view(db, r)
            for r in db.scalars(select(Employee).order_by(Employee.last_name))
        ]

    @app.get("/employees/{employee_id}")
    def employee(employee_id: UUID, db=Depends(runtime.db)):
        return employee_view(db, get_or_404(db, Employee, employee_id))

    @app.post("/employees", status_code=201)
    def create(data: UserCreate, db=Depends(runtime.db)):
        lock(db, 1001)
        values = data.model_dump(
            exclude={"work_phone", "mobile_phone", "password", "primary_contact"}
        )
        row = Employee(
            **values,
            password_hash=password_hash(data.password) if data.password else None,
        )
        db.add(row)
        try:
            db.flush()
            save_contacts(db, row, data, data.primary_contact)
            commit(db)
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                409, "Email, телефон или SIP-номер уже зарегистрирован"
            ) from exc
        return employee_view(db, row)

    @app.patch("/employees/{employee_id}")
    def patch(employee_id: UUID, data: UserPatch, db=Depends(runtime.db)):
        from models.create_employee import EmployeeCreate

        lock(db, 1001)
        row = get_or_404(db, Employee, employee_id)
        changes = data.model_dump(exclude_unset=True)
        if row.role == "ADMIN" and (
            changes.get("role", row.role) != "ADMIN"
            or changes.get("status", row.status) == "BLOCKED"
        ):
            if not db.scalar(
                select(Employee.id).where(
                    Employee.id != row.id,
                    Employee.role == "ADMIN",
                    Employee.status == "ACTIVE",
                    Employee.password_hash.is_not(None),
                )
            ):
                raise HTTPException(
                    409, "Нельзя заблокировать или понизить последнего администратора"
                )
        values = {k: employee_view(db, row).get(k) for k in EmployeeCreate.model_fields}
        values.update({k: v for k, v in changes.items() if k in values})
        from pydantic import ValidationError

        try:
            validated = EmployeeCreate.model_validate(values)
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        for k, v in validated.model_dump(
            exclude={"work_phone", "mobile_phone"}
        ).items():
            setattr(row, k, v)
        if "status" in changes:
            row.status = changes["status"]
        if data.password:
            row.password_hash = password_hash(data.password)
        if data.password or row.status == "BLOCKED":
            db.execute(delete(LoginSession).where(LoginSession.employee_id == row.id))
        primary = data.primary_contact or next(
            (
                c.kind
                for c in db.scalars(
                    select(Contact).where(
                        Contact.employee_id == row.id, Contact.is_primary == True
                    )
                )
            ),
            "mobile",
        )
        save_contacts(db, row, validated, primary)
        commit(db)
        return employee_view(db, row)

    @app.delete("/employees/{employee_id}", status_code=204)
    def remove(employee_id: UUID, db=Depends(runtime.db)):
        lock(db, 1001)
        row = get_or_404(db, Employee, employee_id)
        if (
            row.role == "ADMIN"
            and row.status == "ACTIVE"
            and not db.scalar(
                select(Employee.id).where(
                    Employee.id != row.id,
                    Employee.role == "ADMIN",
                    Employee.status == "ACTIVE",
                    Employee.password_hash.is_not(None),
                )
            )
        ):
            raise HTTPException(409, "Нельзя удалить последнего администратора")
        db.execute(delete(LoginSession).where(LoginSession.employee_id == row.id))
        db.execute(delete(Contact).where(Contact.employee_id == row.id))
        db.delete(row)
        commit(db)

    @app.post("/auth/login")
    def login(data: Login, db=Depends(runtime.db)):
        row = db.scalar(
            select(Employee).where(Employee.email == data.email.strip().lower())
        )
        if (
            not row
            or row.status != "ACTIVE"
            or not password_valid(data.password, row.password_hash)
        ):
            raise HTTPException(
                401, "Неверный email или пароль либо сотрудник заблокирован"
            )
        token = secrets.token_urlsafe(40)
        db.add(
            LoginSession(
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                employee_id=row.id,
                expires_at=now() + timedelta(hours=12),
            )
        )
        commit(db)
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": employee_view(db, row),
        }

    @app.get("/auth/me")
    def me(x_session_token: str = Header(default=""), db=Depends(runtime.db)):
        session = db.get(
            LoginSession, hashlib.sha256(x_session_token.encode()).hexdigest()
        )
        if not session or session.expires_at <= now():
            raise HTTPException(401, "Войдите в систему")
        row = get_or_404(db, Employee, session.employee_id)
        if row.status != "ACTIVE":
            raise HTTPException(401, "Учетная запись заблокирована")
        return employee_view(db, row)

    @app.post("/auth/logout", status_code=204)
    def logout(x_session_token: str = Header(default=""), db=Depends(runtime.db)):
        db.execute(
            delete(LoginSession).where(
                LoginSession.token_hash
                == hashlib.sha256(x_session_token.encode()).hexdigest()
            )
        )
        commit(db)

    @app.post("/auth/password", status_code=204)
    def change_password(
        data: PasswordChange,
        x_session_token: str = Header(default=""),
        db=Depends(runtime.db),
    ):
        user = me(x_session_token, db)
        row = db.get(Employee, UUID(user["id"]))
        if not password_valid(data.old_password, row.password_hash):
            raise HTTPException(403, "Неверный текущий пароль")
        row.password_hash = password_hash(data.new_password)
        db.execute(delete(LoginSession).where(LoginSession.employee_id == row.id))
        commit(db)

    class AlertData(BaseModel):
        dedup_key: str = Field(max_length=200)
        message: str = Field(max_length=5000)

    @app.post("/alerts")
    def add_alert(data: AlertData, db=Depends(runtime.db)):
        lock(db, 1002)
        row = db.scalar(
            select(AdminAlert).where(AdminAlert.dedup_key == data.dedup_key)
        )
        if not row:
            row = AdminAlert(**data.model_dump())
            db.add(row)
            commit(db)
        return row_dict(row)

    @app.get("/alerts")
    def alerts(db=Depends(runtime.db)):
        return [
            row_dict(r)
            for r in db.scalars(
                select(AdminAlert).order_by(AdminAlert.created_at.desc()).limit(200)
            )
        ]

    @app.post("/alerts/{alert_id}/read")
    def read_alert(alert_id: UUID, db=Depends(runtime.db)):
        row = get_or_404(db, AdminAlert, alert_id)
        row.read_at = now()
        commit(db)
        return row_dict(row)

    return app
