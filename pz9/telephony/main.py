import logging
import secrets
from contextlib import asynccontextmanager
from threading import Event, Thread
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from telephony.directory import DirectoryUser, reconcile
from telephony.config import TelephonySettings
from telephony.esl import ESLConnection, dial
from telephony.schemas import Call, CallRequest
from telephony.store import CallConflict, CallStore, timestamp

logger = logging.getLogger(__name__)
security = HTTPBearer()


def create_app(settings=None, store=None, run_worker=True):
    settings = settings or TelephonySettings()
    if store is None:
        if settings.database_url:
            from telephony.postgres_store import PostgresCallStore

            store = PostgresCallStore(settings.database_url)
        else:
            store = CallStore(settings.call_database)

    def authorize(credentials: HTTPAuthorizationCredentials = Depends(security)):
        if not secrets.compare_digest(
            credentials.credentials.encode(), settings.telephony_token.encode()
        ):
            raise HTTPException(401, "Неверный токен телефонного сервиса")

    def worker(stop):
        while not stop.is_set():
            call = None
            try:
                call = store.claim()
                if call:
                    from application.common import remote

                    employee = remote(
                        "users", "GET", f"/employees/{call['employee_id']}"
                    )
                    if (
                        employee["status"] != "ACTIVE"
                        or employee["sip_extension"] != call["sip_extension"]
                    ):
                        store.update(
                            call["id"],
                            status="FAILED",
                            finished_at=timestamp(),
                            last_error="Сотрудник заблокирован или SIP-номер изменен",
                        )
                    else:
                        dial(call, store, settings, stop)
            except HTTPException as exc:
                if call:
                    if exc.status_code >= 500:
                        store.update(
                            call["id"],
                            status="QUEUED",
                            last_error="Сервис сотрудников временно недоступен",
                        )
                    else:
                        store.update(
                            call["id"],
                            status="FAILED",
                            finished_at=timestamp(),
                            last_error="Сотрудник недоступен для звонка",
                        )
            except Exception:
                logger.exception("Call worker failed")
                if call:
                    store.update(
                        call["id"],
                        status="UNKNOWN",
                        finished_at=timestamp(),
                        last_error="Ошибка обработки звонка",
                    )
            stop.wait(0.5 if not call else 2)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        stop = Event()
        thread = None
        if run_worker:
            store.recover()
            thread = Thread(target=worker, args=(stop,), daemon=True)
            thread.start()
            directory_thread = Thread(
                target=directory_worker, args=(stop,), daemon=True
            )
            directory_thread.start()
        yield
        stop.set()
        if thread:
            thread.join(timeout=6)
            directory_thread.join(timeout=7)

    app = FastAPI(
        title="Телефонное оповещение через FreeSWITCH ESL",
        version="0.1.0",
        lifespan=lifespan,
    )

    from application.admin_tables import TableBrowser, mount_admin_tables

    if hasattr(store, "runtime"):
        browser = TableBrowser(store.runtime.engine, "telephony")
    else:
        from sqlalchemy import create_engine
        from sqlalchemy.engine import URL

        browser = TableBrowser(
            create_engine(URL.create("sqlite", database=str(store.path))),
            "telephony",
            table_names=("calls",),
        )
    mount_admin_tables(app, browser, dependencies=[Depends(authorize)])

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready", dependencies=[Depends(authorize)])
    def ready():
        try:
            with ESLConnection(settings) as connection:
                connection.command("api status")
        except Exception as exc:
            raise HTTPException(503, "Нет подключения к FreeSWITCH ESL") from exc
        return {"status": "ok", "freeswitch": "connected"}

    directory_dirty = True

    def directory_worker(stop):
        nonlocal directory_dirty
        import logging
        from application.common import remote

        while not stop.is_set():
            try:
                employees = remote("users", "GET", "/employees")
                users = [
                    DirectoryUser(employee_id=e["id"], sip_extension=e["sip_extension"])
                    for e in employees
                    if e["status"] == "ACTIVE" and e["sip_extension"]
                ]
                directory_dirty = (
                    reconcile(settings.sip_directory, users) or directory_dirty
                )
                if directory_dirty:
                    with ESLConnection(settings) as connection:
                        result = connection.command("api reloadxml")
                        if not result.startswith("+OK"):
                            raise ValueError("reloadxml failed")
                    directory_dirty = False
            except Exception:
                logging.getLogger(__name__).exception(
                    "SIP directory synchronization failed; will retry"
                )
            stop.wait(1)

    @app.put("/directory", dependencies=[Depends(authorize)])
    def synchronize_directory(users: list[DirectoryUser]):
        nonlocal directory_dirty
        try:
            directory_dirty = (
                reconcile(settings.sip_directory, users) or directory_dirty
            )
            if not directory_dirty:
                return {"users": len(users)}
            with ESLConnection(settings) as connection:
                result = connection.command("api reloadxml")
                if not result.startswith("+OK"):
                    raise ValueError("FreeSWITCH rejected reloadxml")
            directory_dirty = False
        except Exception as exc:
            raise HTTPException(503, "Не удалось обновить SIP-каталог") from exc
        return {"users": len(users)}

    @app.post(
        "/calls",
        response_model=Call,
        status_code=202,
        dependencies=[Depends(authorize)],
    )
    def create_call(data: CallRequest):
        try:
            return store.create(data)
        except CallConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/calls", response_model=list[Call], dependencies=[Depends(authorize)])
    def list_calls(incident_id: UUID | None = None):
        return store.list(incident_id)

    @app.post(
        "/calls/{call_id}/cancel",
        response_model=Call,
        dependencies=[Depends(authorize)],
    )
    def cancel_call(call_id: UUID):
        call = store.get(call_id)
        if call is None:
            raise HTTPException(404, "Звонок не найден")
        if not call["finished_at"]:
            if call["status"] == "QUEUED":
                store.update(
                    call_id,
                    status="FAILED",
                    finished_at=timestamp(),
                    last_error="Обзвон отменен: инцидент решен или закрыт",
                )
            else:
                with ESLConnection(settings) as connection:
                    connection.command(f"api uuid_kill {call_id} NORMAL_CLEARING")
        return store.get(call_id)

    @app.get("/calls/{call_id}", response_model=Call, dependencies=[Depends(authorize)])
    def get_call(call_id: UUID):
        call = store.get(call_id)
        if call is None:
            raise HTTPException(404, "Звонок не найден")
        return call

    return app


app = create_app()
