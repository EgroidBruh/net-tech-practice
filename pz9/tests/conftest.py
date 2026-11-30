import importlib
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from application.common import Runtime, TOKEN

pytest_plugins = ["tests.endpoint_report"]


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    clients = {}
    runtimes = {}
    apps = {}

    def remote(service, method, path, data=None, actor=None):
        headers = {"Authorization": "Bearer " + TOKEN}
        if actor:
            headers["X-Actor-ID"] = str(actor)
        response = clients[service].request(method, path, json=data, headers=headers)
        if response.status_code >= 400:
            raise HTTPException(response.status_code, response.json().get("detail"))
        return response.json() if response.content else None

    import application.common as common

    monkeypatch.setattr(common, "remote", remote)
    for name in ("users", "duty", "incidents", "escalation"):
        module = importlib.import_module("application." + name)
        monkeypatch.setattr(module, "remote", remote)
        runtime = Runtime(name, "sqlite://")
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )

        @event.listens_for(engine, "connect")
        def enable_fk(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        runtime.engine = engine
        runtime.sessions = sessionmaker(engine, expire_on_commit=False)
        runtime.start_workers = False
        runtime.init()
        runtimes[name] = runtime
        apps[name] = module.build(runtime)
    for name in apps:
        clients[name] = TestClient(apps[name])
        clients[name].__enter__()
    yield clients, runtimes, apps, remote
    for client in clients.values():
        client.__exit__(None, None, None)


@pytest.fixture
def employee():
    return {
        "first_name": "Егор",
        "last_name": "Коршак",
        "middle_name": None,
        "email": "egor@example.org",
        "position": "Администратор",
        "role": "SHIFT_LEAD",
        "work_phone": "+73431234567",
        "mobile_phone": "+79001234567",
        "sip_extension": "1000",
        "password": "employee-password",
    }
