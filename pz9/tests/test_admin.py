from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Column, DateTime, MetaData, String, Table, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from application.common import TOKEN
from application.tables import CallLog, Incident
from tests.test_gateway import admin_headers, gateway


INTERNAL_HEADERS = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture
def telephone(cluster, tmp_path):
    from telephony.config import TelephonySettings
    from telephony.main import create_app
    from telephony.postgres_store import PostgresCallStore

    store = PostgresCallStore("sqlite://")
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    store.runtime.engine = engine
    store.runtime.sessions = sessionmaker(engine, expire_on_commit=False)
    settings = TelephonySettings(telephony_token=TOKEN)
    with TestClient(create_app(settings, store, run_worker=False)) as client:
        cluster[0]["telephony"] = client
        yield client, store
    cluster[0].pop("telephony")
    engine.dispose()


def test_admin_catalog_and_records_across_five_services(gateway, cluster, telephone):
    assert gateway.get("/admin/", follow_redirects=False).headers["location"] == "/login"
    headers = admin_headers(gateway)
    index = gateway.get("/admin/", headers=headers)
    assert index.status_code == 200, index.text
    assert "Администрирование" in index.text
    assert 'href="/ui/account"' in index.text
    for service, name in [
        ("users", "employees"),
        ("duty", "schedules"),
        ("incidents", "incidents"),
        ("escalation", "escalation_logs"),
        ("telephony", "call_logs"),
    ]:
        assert f'href="/admin/{service}/{name}"' in index.text
        response = gateway.get(f"/admin/{service}/{name}", headers=headers)
        assert response.status_code == 200, response.text
        assert "Структура таблицы" in response.text
    users = cluster[0]["users"]
    assert users.get("/admin/tables").status_code == 401
    assert (
        users.get("/admin/tables/incidents", headers=INTERNAL_HEADERS).status_code == 404
    )
    assert (
        users.get("/admin/tables/sqlite_master", headers=INTERNAL_HEADERS).status_code
        == 404
    )
    assert gateway.get("/admin/unknown/employees", headers=headers).status_code == 404
    assert gateway.post("/admin/users/employees", headers=headers).status_code == 405


@pytest.mark.parametrize("role", ["MANAGER", "SPECIALIST", "SHIFT_LEAD"])
def test_admin_panel_is_restricted_to_admin(gateway, employee, role):
    headers = admin_headers(gateway)
    created = gateway.post(
        "/employees", json={**employee, "role": role}, headers=headers
    )
    assert created.status_code == 201
    token = gateway.post(
        "/auth/login", json={"email": employee["email"], "password": employee["password"]}
    ).json()["access_token"]
    limited = {"Authorization": "Bearer " + token}
    for path in ("/admin/", "/admin/users/employees", "/admin/incidents/incidents"):
        assert gateway.get(path, headers=limited).status_code == 403
    page = gateway.get("/", headers=limited)
    assert page.status_code == 200
    assert 'href="/admin/"' not in page.text


def test_admin_pagination_search_sort_and_html_escaping(gateway, cluster, telephone):
    headers = admin_headers(gateway)
    runtime = cluster[1]["incidents"]
    with runtime.sessions() as db:
        for number in range(6):
            db.add(
                Incident(
                    id=uuid4(), source="manual", error_code=str(number),
                    title=f"Инцидент {number}", severity="INFO",
                    description="<script>alert(1)</script>" if number == 5 else None,
                )
            )
        db.commit()
    internal = cluster[0]["incidents"]
    path = "/admin/tables/incidents?page_size=2&sort=error_code&direction=desc"
    first = internal.get(path, headers=INTERNAL_HEADERS).json()
    second = internal.get(path + "&page=2", headers=INTERNAL_HEADERS).json()
    assert (first["total"], first["pages"], first["page"]) == (6, 3, 1)
    assert [row["error_code"] for row in first["rows"]] == ["5", "4"]
    assert [row["error_code"] for row in second["rows"]] == ["3", "2"]
    assert internal.get(
        "/admin/tables/incidents?q=Инцидент 5", headers=INTERNAL_HEADERS
    ).json()["total"] == 1
    assert internal.get(
        "/admin/tables/incidents?q=%25", headers=INTERNAL_HEADERS
    ).json()["total"] == 0
    page = gateway.get("/admin/incidents/incidents?q=Инцидент 5", headers=headers)
    assert page.status_code == 200, page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "<script>alert(1)</script>" not in page.text
    for query in ("sort=missing", "sort=id;DROP TABLE incidents", "page=0", "page_size=101", "direction=invalid"):
        assert gateway.get(
            "/admin/incidents/incidents?" + query, headers=headers
        ).status_code == 422
    assert internal.get(path, headers=INTERNAL_HEADERS).json()["total"] == 6


def test_admin_masks_credentials_and_supports_migration_table(gateway, cluster):
    headers = admin_headers(gateway)
    users = cluster[0]["users"]
    response = users.get("/admin/tables/employees", headers=INTERNAL_HEADERS).json()
    assert response["rows"][0]["password_hash"] == "[скрыто]"
    assert users.get(
        "/admin/tables/employees?q=pbkdf2", headers=INTERNAL_HEADERS
    ).json()["total"] == 0
    assert users.get(
        "/admin/tables/employees?sort=password_hash", headers=INTERNAL_HEADERS
    ).status_code == 422
    sessions = users.get("/admin/tables/sessions", headers=INTERNAL_HEADERS).json()
    assert sessions["rows"] and all(
        row["token_hash"] == "[скрыто]" for row in sessions["rows"]
    )
    assert sessions["sort"] != "token_hash"
    assert gateway.get(
        "/admin/users/sessions?sort=" + sessions["sort"], headers=headers
    ).status_code == 200
    migration = Table(
        "migration_state", MetaData(), Column("key", String(100), primary_key=True),
        Column("completed_at", DateTime(timezone=True), nullable=False),
    )
    engine = cluster[1]["users"].engine
    migration.create(engine)
    with engine.begin() as db:
        db.execute(migration.insert().values(key="legacy-v1", completed_at=datetime.now(timezone.utc)))
    catalog = users.get("/admin/tables", headers=INTERNAL_HEADERS).json()
    assert any(t["name"] == "migration_state" and t["count"] == 1 for t in catalog["tables"])
    assert gateway.get("/admin/users/migration_state", headers=headers).status_code == 200


def test_admin_raw_call_logs_redact_json_and_sort_payload(gateway, telephone):
    client, store = telephone
    with store.runtime.sessions() as db:
        db.add(CallLog(
            id=uuid4(), incident_id=uuid4(), employee_id=uuid4(), phone_number="+79001234567",
            payload={"title": "Тест звонка", "nested": {"access_token": "private-token"}},
        ))
        db.commit()
    response = client.get(
        "/admin/tables/call_logs?sort=payload", headers=INTERNAL_HEADERS
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["rows"][0]["call_status"] == "QUEUED"
    assert result["rows"][0]["payload"]["nested"]["access_token"] == "[скрыто]"
    assert "private-token" not in response.text
    assert client.get("/admin/tables").status_code in (401, 403)


def test_admin_legacy_telephone_store(tmp_path):
    from telephony.config import TelephonySettings
    from telephony.main import create_app
    from telephony.store import CallStore

    store = CallStore(str(tmp_path / "calls.sqlite3"))
    with TestClient(create_app(TelephonySettings(telephony_token=TOKEN), store, run_worker=False)) as client:
        with store.connection() as db:
            db.execute(
                "INSERT INTO calls (id,payload,status,created_at,updated_at) VALUES (?,?,?,?,?)",
                (str(uuid4()), '{"access_token":"legacy-private-token"}', "QUEUED", "2026-01-01", "2026-01-01"),
            )
        catalog = client.get("/admin/tables", headers=INTERNAL_HEADERS).json()
        assert [table["name"] for table in catalog["tables"]] == ["calls"]
        response = client.get("/admin/tables/calls", headers=INTERNAL_HEADERS)
        assert response.status_code == 200
        assert "legacy-private-token" not in response.text
        assert response.json()["rows"][0]["payload"]["access_token"] == "[скрыто]"
        assert client.get(
            "/admin/tables/calls?q=legacy-private-token", headers=INTERNAL_HEADERS
        ).json()["total"] == 0


def test_admin_index_keeps_available_services_on_partial_outage(gateway, cluster):
    headers = admin_headers(gateway)
    # No telephone client is present in this fixture: simulate its unavailability.
    from application import gateway as module
    from fastapi import HTTPException

    original = module.remote
    def without_telephony(service, method, path, data=None, actor=None):
        if service == "telephony":
            raise HTTPException(503, "Сервис telephony недоступен")
        return original(service, method, path, data, actor)

    from unittest.mock import patch
    with patch.object(module, "remote", without_telephony):
        response = gateway.get("/admin/", headers=headers)
    assert response.status_code == 200
    assert "Сервис telephony недоступен" in response.text
    assert 'href="/admin/users/employees"' in response.text
