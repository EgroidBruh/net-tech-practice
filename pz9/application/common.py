import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import UUID
import httpx
from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from application.tables import BASES

TOKEN = os.getenv(
    "INTERNAL_TOKEN", os.getenv("TELEPHONY_TOKEN", "local-development-token")
)
URLS = {
    name: os.getenv(name.upper() + "_URL", f"http://{name}:8000")
    for name in ("users", "duty", "incidents", "escalation")
}
URLS["telephony"] = os.getenv("TELEPHONY_URL", "http://telephony:8001")


def internal(authorization: str = Header(default="")):
    if not secrets.compare_digest(authorization.encode(), ("Bearer " + TOKEN).encode()):
        raise HTTPException(401, "Служебная авторизация обязательна")


def remote(service, method, path, data=None, actor=None):
    headers = {"Authorization": "Bearer " + TOKEN}
    if actor:
        headers["X-Actor-ID"] = str(actor)
    try:
        with httpx.Client(timeout=6, trust_env=False) as client:
            response = client.request(
                method,
                URLS[service] + path,
                json=jsonable_encoder(data) if data is not None else None,
                headers=headers,
            )
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                detail = response.text
            raise HTTPException(response.status_code, detail)
        return response.json() if response.content else None
    except httpx.HTTPError as exc:
        raise HTTPException(503, f"Сервис {service} недоступен") from exc


def row_dict(row):
    return jsonable_encoder(
        {attr.key: getattr(row, attr.key) for attr in inspect(row).mapper.column_attrs}
    )


def get_or_404(db, model, value):
    row = db.get(model, value)
    if row is None:
        raise HTTPException(404, "Запись не найдена")
    return row


def lock(db, key):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def commit(db):
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            409, "Конфликт уникальных данных или связанных записей"
        ) from exc


class Runtime:
    def __init__(self, kind, url=None):
        self.kind = kind
        self.start_workers = True
        self.engine = create_engine(
            url or os.environ["DATABASE_URL"], pool_pre_ping=True
        )
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def init(self):
        BASES[self.kind].metadata.create_all(self.engine)

    def db(self):
        with self.sessions() as db:
            yield db


def service_app(runtime, title, startup=None, worker=None):
    @asynccontextmanager
    async def lifespan(app):
        runtime.init()
        if startup:
            startup()
        if worker and runtime.start_workers:
            from threading import Event, Thread

            stop = Event()
            thread = Thread(target=worker, args=(stop,), daemon=True)
            thread.start()
        yield
        if worker and runtime.start_workers:
            stop.set()
            thread.join(timeout=8)

    app = FastAPI(title=title, dependencies=[Depends(internal)], lifespan=lifespan)

    from application.admin_tables import TableBrowser, mount_admin_tables

    mount_admin_tables(app, TableBrowser(runtime.engine, runtime.kind))

    @app.get("/health")
    def health():
        with runtime.engine.connect() as c:
            c.execute(text("SELECT 1"))
        return {"status": "ok", "service": runtime.kind}

    return app


def alert(key, message):
    remote("users", "POST", "/alerts", {"dedup_key": key, "message": message})
