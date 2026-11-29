from datetime import date, datetime
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, AwareDatetime, model_validator
from models.create_employee import EmployeeCreate, EmployeePatch


class UserCreate(EmployeeCreate):
    primary_contact: Literal["work", "mobile"] = "mobile"
    password: str | None = Field(default=None, min_length=10, max_length=200)


class UserPatch(EmployeePatch):
    primary_contact: Literal["work", "mobile"] | None = None
    status: Literal["ACTIVE", "BLOCKED"] | None = None
    password: str | None = Field(default=None, min_length=10, max_length=200)


class Login(BaseModel):
    email: str
    password: str = Field(max_length=200)


class PasswordChange(BaseModel):
    old_password: str
    new_password: str = Field(min_length=10, max_length=200)


class ScheduleData(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=150)
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def interval(self):
        if self.end_date < self.start_date:
            raise ValueError("Конец графика раньше начала")
        return self


class ShiftData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: UUID
    schedule_id: UUID
    role_type: Literal["PRIMARY", "SECONDARY"] = "PRIMARY"
    start_time: AwareDatetime
    end_time: AwareDatetime

    @model_validator(mode="after")
    def interval(self):
        if self.end_time <= self.start_time:
            raise ValueError("Конец смены должен быть позже начала")
        return self


class IncidentData(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: str = Field(min_length=1, max_length=100)
    error_code: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    severity: Literal["INFO", "WARNING", "CRITICAL"]
    policy_id: UUID | None = None


class IncidentEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"] | None = None
    description: str | None = Field(default=None, max_length=5000)
    title: str | None = Field(default=None, min_length=1, max_length=255)
    severity: Literal["INFO", "WARNING", "CRITICAL"] | None = None
    comment: str | None = Field(default=None, max_length=5000)


class PolicyData(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    timeout_seconds: int = Field(default=30, ge=1, le=120)
    max_retry_count: int = Field(default=1, ge=0, le=5)
    retry_delay_seconds: int = Field(default=5, ge=1, le=300)
    is_default: bool = False
    employee_ids: list[UUID] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.employee_ids)) != len(self.employee_ids):
            raise ValueError("Дублирующиеся сотрудники в цепочке")
        return self


class JobRequest(BaseModel):
    id: UUID
    incident_id: UUID
    title: str
    description: str | None = None
    severity: str
    policy_id: UUID | None = None
