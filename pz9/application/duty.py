from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from sqlalchemy import select, delete
from application.common import *
from application.tables import Schedule, DutyShift, DefaultDuty, now
from application.schemas import ScheduleData, ShiftData
from models.current_duty import DefaultDuty as DefaultData

ZONE = ZoneInfo(os.getenv("UI_TIMEZONE", "Asia/Yekaterinburg"))


def build(runtime):
    app = service_app(runtime, "Duty Schedule Service")

    def active_employee(employee_id):
        e = remote("users", "GET", f"/employees/{employee_id}")
        if e["status"] != "ACTIVE":
            raise HTTPException(422, "Сотрудник заблокирован")
        return e

    def valid_shift(db, data, exclude=None):
        active_employee(data.employee_id)
        schedule = get_or_404(db, Schedule, data.schedule_id)
        if (
            data.start_time.astimezone(ZONE).date() < schedule.start_date
            or data.end_time.astimezone(ZONE).date() > schedule.end_date
        ):
            raise HTTPException(422, "Смена выходит за даты графика")
        query = select(DutyShift).where(
            DutyShift.start_time <= data.end_time, DutyShift.end_time >= data.start_time
        )
        if exclude:
            query = query.where(DutyShift.id != exclude)
        for other in db.scalars(query):
            if (
                other.role_type == data.role_type
                or other.employee_id == data.employee_id
            ):
                raise HTTPException(
                    409, "Пересечение смен одной роли или одного сотрудника"
                )

    @app.get("/schedules")
    def schedules(db=Depends(runtime.db)):
        return [
            row_dict(r)
            for r in db.scalars(select(Schedule).order_by(Schedule.start_date))
        ]

    @app.post("/schedules", status_code=201)
    def create_schedule(data: ScheduleData, db=Depends(runtime.db)):
        row = Schedule(**data.model_dump())
        db.add(row)
        commit(db)
        return row_dict(row)

    @app.put("/schedules/{schedule_id}")
    def update_schedule(schedule_id: UUID, data: ScheduleData, db=Depends(runtime.db)):
        lock(db, 2001)
        row = get_or_404(db, Schedule, schedule_id)
        for shift in db.scalars(
            select(DutyShift).where(DutyShift.schedule_id == row.id)
        ):
            if (
                shift.start_time.astimezone(ZONE).date() < data.start_date
                or shift.end_time.astimezone(ZONE).date() > data.end_date
            ):
                raise HTTPException(409, "Новые даты исключают существующие смены")
        for k, v in data.model_dump().items():
            setattr(row, k, v)
        commit(db)
        return row_dict(row)

    @app.delete("/schedules/{schedule_id}", status_code=204)
    def delete_schedule(schedule_id: UUID, db=Depends(runtime.db)):
        row = get_or_404(db, Schedule, schedule_id)
        if db.scalar(select(DutyShift.id).where(DutyShift.schedule_id == row.id)):
            raise HTTPException(409, "Сначала удалите смены графика")
        db.delete(row)
        commit(db)

    @app.get("/duty/shifts")
    def shifts(db=Depends(runtime.db)):
        return [
            row_dict(r)
            for r in db.scalars(select(DutyShift).order_by(DutyShift.start_time))
        ]

    @app.post("/duty/shifts", status_code=201)
    def create_shift(data: ShiftData, db=Depends(runtime.db)):
        lock(db, 2001)
        valid_shift(db, data)
        row = DutyShift(**data.model_dump())
        db.add(row)
        commit(db)
        return row_dict(row)

    @app.put("/duty/shifts/{shift_id}")
    @app.patch("/duty/shifts/{shift_id}")
    def update_shift(shift_id: UUID, data: ShiftData, db=Depends(runtime.db)):
        lock(db, 2001)
        row = get_or_404(db, DutyShift, shift_id)
        valid_shift(db, data, row.id)
        for k, v in data.model_dump().items():
            setattr(row, k, v)
        commit(db)
        return row_dict(row)

    @app.delete("/duty/shifts/{shift_id}", status_code=204)
    def delete_shift(shift_id: UUID, db=Depends(runtime.db)):
        lock(db, 2001)
        db.delete(get_or_404(db, DutyShift, shift_id))
        commit(db)

    @app.get("/duty/default")
    def default(db=Depends(runtime.db)):
        row = db.get(DefaultDuty, 1)
        return row_dict(row) if row else None

    @app.put("/duty/default")
    @app.patch("/duty/default")
    def set_default(data: DefaultData, db=Depends(runtime.db)):
        e = active_employee(data.employee_id)
        if e["role"] != "SHIFT_LEAD":
            raise HTTPException(422, "Дежурный по умолчанию должен быть старшим смены")
        lock(db, 2001)
        row = db.get(DefaultDuty, 1)
        if not row:
            row = DefaultDuty(id=1)
            db.add(row)
        row.employee_id = data.employee_id
        commit(db)
        return row_dict(row)

    @app.delete("/duty/default", status_code=204)
    def delete_default(db=Depends(runtime.db)):
        row = db.get(DefaultDuty, 1)
        if row:
            db.delete(row)
            commit(db)

    @app.get("/duty/references/{employee_id}")
    def references(employee_id: UUID, db=Depends(runtime.db)):
        return {
            "in_use": bool(
                db.scalar(
                    select(DutyShift.id).where(DutyShift.employee_id == employee_id)
                )
                or db.scalar(
                    select(DefaultDuty.id).where(DefaultDuty.employee_id == employee_id)
                )
            )
        }

    def target(e, source):
        return {
            "employee_id": e["id"],
            "name": " ".join(
                filter(None, [e["last_name"], e["first_name"], e["middle_name"]])
            ),
            "phone_number": e["phone_number"],
            "sip_extension": e["sip_extension"],
            "source": source,
            "resolved_at": now().isoformat(),
        }

    @app.get("/duty/responders")
    def responders(db=Depends(runtime.db)):
        employees = {e["id"]: e for e in remote("users", "GET", "/employees")}
        current = now()
        targets = []
        for role in ("PRIMARY", "SECONDARY"):
            shift = db.scalar(
                select(DutyShift).where(
                    DutyShift.role_type == role,
                    DutyShift.start_time <= current,
                    DutyShift.end_time >= current,
                )
            )
            e = employees.get(str(shift.employee_id)) if shift else None
            if e and e["status"] == "ACTIVE":
                targets.append(
                    target(e, "schedule" if role == "PRIMARY" else "secondary")
                )
        if not targets or targets[0]["source"] != "schedule":
            alert(
                "no-primary:" + str(current.date()),
                "Нет активного основного дежурного. Используется резервный сотрудник или дежурный по умолчанию.",
            )
        default = db.get(DefaultDuty, 1)
        e = employees.get(str(default.employee_id)) if default else None
        if (
            e
            and e["status"] == "ACTIVE"
            and e["role"] == "SHIFT_LEAD"
            and e["id"] not in {t["employee_id"] for t in targets}
        ):
            targets.append(target(e, "default"))
        if not targets:
            alert(
                "no-duty:" + str(current.date()),
                "Не найден действующий дежурный и дежурный по умолчанию. Телефонное оповещение невозможно.",
            )
        return targets

    @app.get("/duty/current")
    def current(db=Depends(runtime.db)):
        targets = responders(db)
        if not targets:
            raise HTTPException(503, "Не найден ответственный специалист")
        return targets[0]

    return app
