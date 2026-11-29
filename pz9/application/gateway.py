"""Authenticated UI/API gateway. No business tables or database credentials."""

import calendar, hashlib, hmac, json, os, re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import UUID
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import httpx
from fastapi import FastAPI, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ValidationError
from application.common import TOKEN, URLS, remote
from application.schemas import *
from models.current_duty import DefaultDuty

ROOT = Path(__file__).resolve().parent.parent
ZONE = ZoneInfo(os.getenv("UI_TIMEZONE", "Asia/Yekaterinburg"))
app = FastAPI(title="Дежурная служба — API", version="1.0.0")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")


def localtime(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(ZONE).strftime("%d.%m.%Y %H:%M")


templates.env.filters["localtime"] = localtime
templates.env.filters["db_value"] = lambda value: (
    json.dumps(value, ensure_ascii=False, indent=2)
    if isinstance(value, (dict, list, bool))
    else str(value)
)
security = HTTPBearer(auto_error=False)
MANAGERS = {"ADMIN", "MANAGER"}
ADMIN_SERVICES = {
    "users": "Сотрудники и доступ",
    "duty": "Графики и дежурства",
    "incidents": "Инциденты и доставка",
    "escalation": "Правила и эскалация",
    "telephony": "Телефонное оповещение",
}


def token_for(request, credentials=None):
    return (
        credentials.credentials if credentials else request.cookies.get("session", "")
    )


def auth_remote(method, path, token, data=None):
    try:
        response = httpx.request(
            method,
            URLS["users"] + path,
            json=jsonable_encoder(data) if data is not None else None,
            headers={"Authorization": "Bearer " + TOKEN, "X-Session-Token": token},
            timeout=6,
            trust_env=False,
        )
        if response.status_code >= 400:
            raise HTTPException(
                response.status_code, response.json().get("detail", "Ошибка входа")
            )
        return response.json() if response.content else None
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Сервис сотрудников недоступен") from exc


def current(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    return auth_remote("GET", "/auth/me", token_for(request, credentials))


def administrator(user=Depends(current)):
    if user["role"] != "ADMIN":
        raise HTTPException(403, "Панель администрирования доступна только ADMIN")
    return user


def csrf(token):
    return hmac.new(TOKEN.encode(), token.encode(), hashlib.sha256).hexdigest()


def check_csrf(request, submitted):
    if not hmac.compare_digest(
        str(submitted).encode(), csrf(request.cookies.get("session", "")).encode()
    ):
        raise HTTPException(403, "Форма устарела: обновите страницу")


def allowed(user, method, path, data=None):
    if method in ("GET", "HEAD"):
        if path.startswith("/alerts") and user["role"] not in MANAGERS:
            raise HTTPException(
                403, "Уведомления доступны руководителю и администратору"
            )
        return
    management = path.startswith(
        ("/employees", "/schedules", "/duty", "/policies", "/alerts")
    ) or (method == "DELETE")
    if management and user["role"] not in MANAGERS:
        raise HTTPException(403, "Недостаточно прав")
    if path.startswith("/employees") and user["role"] != "ADMIN":
        if data and data.get("role") == "ADMIN":
            raise HTTPException(
                403, "Назначать администратора может только администратор"
            )
        parts = path.split("/")
        if len(parts) == 3:
            existing = remote("users", "GET", path)
            if existing["role"] == "ADMIN":
                raise HTTPException(
                    403, "Изменять администратора может только администратор"
                )


def forward(user, method, path, data=None):
    allowed(user, method, path, data)
    if path.startswith("/employees") or path.startswith("/alerts"):
        service = "users"
    elif path.startswith(("/schedules", "/duty")):
        service = "duty"
    elif path.startswith(("/policies", "/escalation", "/jobs")):
        service = "escalation"
    elif path.split("?")[0] == "/calls":
        service = "telephony"
    else:
        service = "incidents"
    if (
        method == "PATCH"
        and path.startswith("/employees/")
        and data
        and "role" in data
        and data["role"] != "SHIFT_LEAD"
    ):
        default = remote("duty", "GET", "/duty/default")
        if default and default["employee_id"] == path.split("/")[-1]:
            raise HTTPException(409, "Сначала измените дежурного по умолчанию")
    if method == "DELETE" and path.startswith("/employees/"):
        employee_id = path.split("/")[-1]
        for svc, ref in [
            ("duty", f"/duty/references/{employee_id}"),
            ("escalation", f"/policies/references/employee/{employee_id}"),
        ]:
            if remote(svc, "GET", ref)["in_use"]:
                raise HTTPException(
                    409,
                    "Сотрудник используется в сменах, назначении по умолчанию или правилах эскалации",
                )
    if method == "GET" and path.startswith("/incidents/") and path.endswith("/calls"):
        incident_id = path.split("/")[2]
        remote("incidents", "GET", f"/incidents/{incident_id}")
        return remote("telephony", "GET", f"/calls?incident_id={incident_id}")
    return remote(service, method, path, data, actor=user["id"])


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    if exc.status_code == 401 and (
        request.url.path in ("/", "/admin")
        or request.url.path.startswith(("/ui", "/admin/"))
    ):
        return RedirectResponse("/login", 303)
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers={"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None,
    )


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok", "service": "gateway"}


@app.post("/auth/login", tags=["Вход"])
def login_api(data: Login):
    return remote("users", "POST", "/auth/login", data.model_dump())


@app.get("/auth/me", tags=["Вход"])
def me(user=Depends(current)):
    return user


@app.post("/auth/logout", status_code=204, tags=["Вход"])
def logout_api(
    request: Request,
    user=Depends(current),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    if not credentials:
        check_csrf(request, request.headers.get("X-CSRF-Token", ""))
    auth_remote("POST", "/auth/logout", token_for(request, credentials))
    response = Response(status_code=204)
    response.delete_cookie("session")
    return response


@app.post("/auth/password", status_code=204, tags=["Вход"])
def password_api(
    data: PasswordChange,
    request: Request,
    user=Depends(current),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    if not credentials:
        check_csrf(request, request.headers.get("X-CSRF-Token", ""))
    auth_remote(
        "POST", "/auth/password", token_for(request, credentials), data.model_dump()
    )
    return Response(status_code=204)


# Explicit routes preserve useful request schemas in Swagger.
def register(path, method, model=None, tag="API", status=200):
    if model:

        def endpoint(
            request: Request,
            data: model,
            user=Depends(current),
            credentials: HTTPAuthorizationCredentials | None = Depends(security),
        ):
            if not credentials:
                check_csrf(request, request.headers.get("X-CSRF-Token", ""))
            target = request.url.path + (
                "?" + request.url.query if request.url.query else ""
            )
            result = forward(user, method, target, data.model_dump(exclude_unset=True))
            return Response(status_code=204) if status == 204 else result
    else:

        def endpoint(
            request: Request,
            user=Depends(current),
            credentials: HTTPAuthorizationCredentials | None = Depends(security),
        ):
            if method not in ("GET", "HEAD") and not credentials:
                check_csrf(request, request.headers.get("X-CSRF-Token", ""))
            target = request.url.path + (
                "?" + request.url.query if request.url.query else ""
            )
            result = forward(user, method, target, {} if method == "POST" else None)
            return Response(status_code=204) if status == 204 else result

    endpoint.__name__ = (
        method.lower() + "_" + path.replace("/", "_").replace("{", "").replace("}", "")
    )
    parameters = []
    if "{id}" in path:
        parameters.append(
            {
                "name": "id",
                "in": "path",
                "required": True,
                "schema": {"type": "string", "format": "uuid"},
            }
        )
    if path in ("/jobs", "/escalation/logs", "/calls"):
        parameters.append(
            {
                "name": "incident_id",
                "in": "query",
                "required": False,
                "schema": {"type": "string", "format": "uuid"},
            }
        )
    app.add_api_route(
        path,
        endpoint,
        methods=[method],
        tags=[tag],
        status_code=status,
        openapi_extra={"parameters": parameters},
    )


for collection, model, edit in [
    ("employees", UserCreate, UserPatch),
    ("schedules", ScheduleData, ScheduleData),
    ("policies", PolicyData, PolicyData),
]:
    register("/" + collection, "GET", tag=collection)
    register("/" + collection, "POST", model, collection, 201)
    register(
        "/" + collection + "/{id}",
        "PATCH" if collection == "employees" else "PUT",
        edit,
        collection,
    )
    register("/" + collection + "/{id}", "DELETE", tag=collection, status=204)
register("/employees/{id}", "GET", tag="employees")
register("/policies/{id}", "GET", tag="policies")
for method in ("GET", "POST"):
    register(
        "/duty/shifts",
        method,
        ShiftData if method == "POST" else None,
        "Дежурства",
        201 if method == "POST" else 200,
    )
register("/duty/shifts/{id}", "PUT", ShiftData, "Дежурства")
register("/duty/shifts/{id}", "DELETE", tag="Дежурства", status=204)
for endpoint in ("current", "responders", "default"):
    register("/duty/" + endpoint, "GET", tag="Дежурства")
register("/duty/default", "PUT", DefaultDuty, "Дежурства")
register("/duty/default", "DELETE", tag="Дежурства", status=204)
register("/incidents", "GET", tag="Инциденты")
register("/incidents", "POST", IncidentData, "Инциденты", 201)
register("/incidents/{id}", "GET", tag="Инциденты")
register("/incidents/{id}", "PATCH", IncidentEdit, "Инциденты")
register("/incidents/{id}", "DELETE", tag="Инциденты", status=204)
for endpoint in ("history", "events", "calls", "delivery"):
    register("/incidents/{id}/" + endpoint, "GET", tag="Инциденты")
register("/incidents/{id}/calls", "POST", tag="Инциденты", status=201)
for endpoint in ("/jobs", "/escalation/logs", "/alerts", "/calls"):
    register(endpoint, "GET", tag="Журналы")
register("/alerts/{id}/read", "POST", tag="Журналы")


@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="login.html", context={"error": None}
    )


@app.post("/login", include_in_schema=False)
async def login_form(request: Request):
    # Same-site cookies and Origin validation also cover login CSRF.
    if request.headers.get("origin") and request.headers["origin"].rstrip("/") != str(
        request.base_url
    ).rstrip("/"):
        raise HTTPException(403, "Недопустимый источник формы")
    values = dict(await request.form())
    try:
        result = remote(
            "users", "POST", "/auth/login", Login.model_validate(values).model_dump()
        )
    except (HTTPException, ValidationError) as exc:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": getattr(exc, "detail", "Проверьте email и пароль")},
            status_code=401,
        )
    response = RedirectResponse("/", 303)
    response.set_cookie(
        "session",
        result["access_token"],
        httponly=True,
        samesite="strict",
        secure=os.getenv("COOKIE_SECURE", "false").lower() == "true",
        max_age=43200,
    )
    return response


@app.post("/logout", include_in_schema=False)
async def logout_form(request: Request, user=Depends(current)):
    form = await request.form()
    check_csrf(request, form.get("csrf", ""))
    auth_remote("POST", "/auth/logout", request.cookies.get("session", ""))
    response = RedirectResponse("/login", 303)
    response.delete_cookie("session")
    return response


def render(request, user, page, error=None, values=None, status=200):
    employees = remote("users", "GET", "/employees")
    shifts = remote("duty", "GET", "/duty/shifts")
    for shift in shifts:
        for key in ("start_time", "end_time"):
            shift[key] = datetime.fromisoformat(shift[key]).astimezone(ZONE).isoformat()
    schedules = remote("duty", "GET", "/schedules")
    incidents = remote("incidents", "GET", "/incidents")
    default = remote("duty", "GET", "/duty/default")
    try:
        duty = remote("duty", "GET", "/duty/current")
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        duty = None
    month = request.query_params.get("month", datetime.now(ZONE).strftime("%Y-%m"))
    try:
        first = date.fromisoformat(month + "-01")
    except ValueError:
        first = datetime.now(ZONE).date().replace(day=1)
    days = calendar.Calendar(firstweekday=0).monthdatescalendar(first.year, first.month)
    calendar_rows = []
    for week in days:
        calendar_rows.append(
            [
                {
                    "date": d,
                    "shifts": [
                        s
                        for s in shifts
                        if datetime.fromisoformat(s["start_time"])
                        .astimezone(ZONE)
                        .date()
                        <= d
                        <= datetime.fromisoformat(s["end_time"]).astimezone(ZONE).date()
                    ],
                }
                for d in week
            ]
        )
    context = {
        "request": request,
        "user": user,
        "can_manage": user["role"] in MANAGERS,
        "page": page,
        "employees": employees,
        "employee_map": {e["id"]: e for e in employees},
        "shifts": shifts,
        "schedules": schedules,
        "schedule_map": {s["id"]: s for s in schedules},
        "incidents": incidents,
        "current": duty,
        "default_id": default["employee_id"] if default else None,
        "timezone": str(ZONE),
        "roles": ["SPECIALIST", "SHIFT_LEAD", "MANAGER", "ADMIN"],
        "severities": ["INFO", "WARNING", "CRITICAL"],
        "statuses": ["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"],
        "policies": remote("escalation", "GET", "/policies"),
        "alerts": remote("users", "GET", "/alerts") if user["role"] in MANAGERS else [],
        "error": error,
        "values": values or {},
        "saved": request.query_params.get("saved") == "1",
        "csrf": csrf(request.cookies.get("session", "")),
        "calendar_rows": calendar_rows,
        "month": first.strftime("%Y-%m"),
    }
    return templates.TemplateResponse(
        request=request, name=page + ".html", context=context, status_code=status
    )


@app.get("/", include_in_schema=False)
def home(request: Request, user=Depends(current)):
    return render(request, user, "home")


def admin_context(request, user):
    return {
        "request": request,
        "user": user,
        "can_manage": True,
        "page": "admin",
        "csrf": csrf(request.cookies.get("session", "")),
    }


@app.get("/admin/", response_class=HTMLResponse, include_in_schema=False)
def admin_index(request: Request, user=Depends(administrator)):
    def catalog(item):
        service, label = item
        try:
            return {**remote(service, "GET", "/admin/tables"), "label": label}
        except HTTPException as exc:
            return {"service": service, "label": label, "error": str(exc.detail)}

    with ThreadPoolExecutor(max_workers=len(ADMIN_SERVICES)) as pool:
        databases = list(pool.map(catalog, ADMIN_SERVICES.items()))
    return templates.TemplateResponse(
        request=request,
        name="admin_index.html",
        context={**admin_context(request, user), "databases": databases},
    )


@app.get(
    "/admin/{service}/{table_name}",
    response_class=HTMLResponse,
    include_in_schema=False,
)
def admin_table(
    service: str,
    table_name: str,
    request: Request,
    page: int = Query(default=1, ge=1, le=1_000_000),
    page_size: int = Query(default=25, ge=1, le=100),
    q: str = Query(default="", max_length=200),
    sort: str | None = Query(default=None, max_length=100),
    direction: str = Query(default="asc", pattern="^(asc|desc)$"),
    user=Depends(administrator),
):
    if service not in ADMIN_SERVICES or not re.fullmatch(r"[a-z][a-z0-9_]*", table_name):
        raise HTTPException(404, "База или таблица не найдена")
    parameters = {
        "page": page,
        "page_size": page_size,
        "q": q,
        "direction": direction,
    }
    if sort:
        parameters["sort"] = sort
    table = remote(
        service, "GET", f"/admin/tables/{table_name}?{urlencode(parameters)}"
    )
    for column in table["columns"]:
        column["sort_url"] = str(
            request.url.include_query_params(
                sort=column["name"],
                direction=(
                    "desc"
                    if table["sort"] == column["name"] and direction == "asc"
                    else "asc"
                ),
                page=1,
            )
        )
    return templates.TemplateResponse(
        request=request,
        name="admin_table.html",
        context={
            **admin_context(request, user),
            "table": table,
            "service_label": ADMIN_SERVICES[service],
            "previous_url": str(request.url.include_query_params(page=table["page"] - 1)),
            "next_url": str(request.url.include_query_params(page=table["page"] + 1)),
        },
    )


@app.get("/ui/{page}", include_in_schema=False)
def page_view(page: str, request: Request, user=Depends(current)):
    if page not in {"employees", "duty", "incidents", "policies", "alerts", "account"}:
        raise HTTPException(404)
    if page in {"alerts", "policies"} and user["role"] not in MANAGERS:
        raise HTTPException(403, "Недостаточно прав")
    return render(request, user, page)


@app.get("/ui/incidents/{incident_id}", include_in_schema=False)
def detail(incident_id: UUID, request: Request, user=Depends(current)):
    employees = remote("users", "GET", "/employees")
    context = {
        "page": "incidents",
        "user": user,
        "can_manage": user["role"] in MANAGERS,
        "csrf": csrf(request.cookies.get("session", "")),
        "incident": remote("incidents", "GET", f"/incidents/{incident_id}"),
        "history": remote("incidents", "GET", f"/incidents/{incident_id}/history"),
        "events": remote("incidents", "GET", f"/incidents/{incident_id}/events"),
        "calls": remote("telephony", "GET", f"/calls?incident_id={incident_id}"),
        "logs": remote(
            "escalation", "GET", f"/escalation/logs?incident_id={incident_id}"
        ),
        "jobs": remote("escalation", "GET", f"/jobs?incident_id={incident_id}"),
        "delivery": remote("incidents", "GET", f"/incidents/{incident_id}/delivery"),
        "employee_map": {e["id"]: e for e in employees},
        "timezone": str(ZONE),
        "statuses": ["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"],
        "error": request.query_params.get("error"),
        "saved": request.query_params.get("saved") == "1",
    }
    return templates.TemplateResponse(
        request=request, name="detail.html", context=context
    )


@app.post("/ui/action/{action}", include_in_schema=False)
async def form_action(action: str, request: Request, user=Depends(current)):
    data = dict(await request.form())
    check_csrf(request, data.pop("csrf", ""))
    identifier = data.pop("id", "")
    page = "home"
    try:
        if action in ("employee-create", "employee-edit"):
            page = "employees"
            data = {
                k: (None if v == "" and k in {"middle_name", "sip_extension"} else v)
                for k, v in data.items()
            }
            if not data.get("password"):
                data.pop("password", None)
            if action == "employee-create":
                data = UserCreate.model_validate(data).model_dump()
                method = "POST"
                path = "/employees"
            else:
                data = UserPatch.model_validate(data).model_dump(exclude_unset=True)
                method = "PATCH"
                path = "/employees/" + str(UUID(identifier))
        elif action == "employee-status":
            page = "employees"
            method = "PATCH"
            path = "/employees/" + str(UUID(identifier))
            data = {"status": data["status"]}
        elif action == "employee-delete":
            page = "employees"
            method = "DELETE"
            path = "/employees/" + str(UUID(identifier))
            data = None
        elif action in ("schedule-create", "schedule-edit"):
            page = "duty"
            data = ScheduleData.model_validate(data).model_dump()
            method = "POST" if action.endswith("create") else "PUT"
            path = "/schedules" + (
                "" if method == "POST" else "/" + str(UUID(identifier))
            )
        elif action == "schedule-delete":
            page = "duty"
            method = "DELETE"
            path = "/schedules/" + str(UUID(identifier))
            data = None
        elif action in ("shift-create", "shift-edit"):
            page = "duty"
            for key in ("start_time", "end_time"):
                parsed = datetime.fromisoformat(data[key])
                data[key] = (
                    parsed.replace(tzinfo=ZONE) if parsed.tzinfo is None else parsed
                )
            data = ShiftData.model_validate(data).model_dump()
            method = "POST" if action.endswith("create") else "PUT"
            path = "/duty/shifts" + (
                "" if method == "POST" else "/" + str(UUID(identifier))
            )
        elif action == "shift-delete":
            page = "duty"
            method = "DELETE"
            path = "/duty/shifts/" + str(UUID(identifier))
            data = None
        elif action == "default":
            page = "duty"
            method = "PUT"
            path = "/duty/default"
            data = DefaultDuty.model_validate(data).model_dump()
        elif action == "default-delete":
            page = "duty"
            method = "DELETE"
            path = "/duty/default"
            data = None
        elif action == "incident-create":
            page = "incidents"
            data["policy_id"] = data.get("policy_id") or None
            data = IncidentData.model_validate(data).model_dump()
            method = "POST"
            path = "/incidents"
        elif action == "incident-edit":
            page = "detail"
            data = IncidentEdit.model_validate(data).model_dump(exclude_unset=True)
            method = "PATCH"
            path = "/incidents/" + str(UUID(identifier))
        elif action == "call-retry":
            page = "detail"
            method = "POST"
            path = "/incidents/" + str(UUID(identifier)) + "/calls"
            data = {}
        elif action in ("policy-create", "policy-edit"):
            page = "policies"
            data["is_default"] = data.get("is_default") == "on"
            data["employee_ids"] = [
                UUID(v.strip()) for v in data.pop("chain", "").split(",") if v.strip()
            ]
            data = PolicyData.model_validate(data).model_dump()
            method = "POST" if action.endswith("create") else "PUT"
            path = "/policies" + (
                "" if method == "POST" else "/" + str(UUID(identifier))
            )
        elif action == "policy-delete":
            page = "policies"
            method = "DELETE"
            path = "/policies/" + str(UUID(identifier))
            data = None
        elif action == "alert-read":
            page = "alerts"
            method = "POST"
            path = "/alerts/" + str(UUID(identifier)) + "/read"
            data = {}
        elif action == "password":
            page = "account"
            payload = PasswordChange.model_validate(data)
            auth_remote(
                "POST",
                "/auth/password",
                request.cookies.get("session", ""),
                payload.model_dump(),
            )
            response = RedirectResponse("/login", 303)
            response.delete_cookie("session")
            return response
        else:
            raise HTTPException(404, "Действие не найдено")
        forward(user, method, path, jsonable_encoder(data))
    except (HTTPException, ValidationError, ValueError, KeyError) as exc:
        message = str(getattr(exc, "detail", exc))
        if page == "detail":
            from urllib.parse import urlencode

            return RedirectResponse(
                "/ui/incidents/" + identifier + "?" + urlencode({"error": message}), 303
            )
        return render(
            request,
            user,
            page,
            message,
            data if isinstance(data, dict) else {},
            getattr(exc, "status_code", 422),
        )
    destination = "/ui/incidents/" + identifier if page == "detail" else "/ui/" + page
    return RedirectResponse(destination + "?saved=1", 303)
