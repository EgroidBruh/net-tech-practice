import pytest
from fastapi.testclient import TestClient
from application.common import TOKEN
from fastapi import HTTPException


@pytest.fixture
def gateway(cluster, monkeypatch):
    from application import gateway as gw

    clients, _, _, remote = cluster
    monkeypatch.setattr(gw, "remote", remote)

    def auth_remote(method, path, token, data=None):
        r = clients["users"].request(
            method,
            path,
            json=data,
            headers={"Authorization": "Bearer " + TOKEN, "X-Session-Token": token},
        )
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.json()["detail"])
        return r.json() if r.content else None

    monkeypatch.setattr(gw, "auth_remote", auth_remote)
    with TestClient(gw.app) as client:
        yield client


def admin_headers(gateway):
    login = gateway.post(
        "/auth/login",
        json={"email": "admin@example.org", "password": "admin-change-me-2026"},
    )
    assert login.status_code == 200, login.text
    return {"Authorization": "Bearer " + login.json()["access_token"]}


def test_swagger_rbac_login_and_ui(gateway, employee):
    assert gateway.get("/employees").status_code == 401
    assert gateway.get("/").url.path == "/login"
    schema = gateway.get("/openapi.json").json()
    assert any(
        p["name"] == "id"
        for p in schema["paths"]["/employees/{id}"]["patch"]["parameters"]
    )
    headers = admin_headers(gateway)
    user = gateway.post(
        "/employees", json={**employee, "role": "SPECIALIST"}, headers=headers
    )
    assert user.status_code == 201, user.text
    login = gateway.post(
        "/auth/login",
        json={"email": employee["email"], "password": employee["password"]},
    ).json()
    limited = {"Authorization": "Bearer " + login["access_token"]}
    assert (
        gateway.post(
            "/schedules",
            json={"title": "x", "start_date": "2026-01-01", "end_date": "2026-12-31"},
            headers=limited,
        ).status_code
        == 403
    )
    assert (
        gateway.patch(
            "/employees/" + user.json()["id"], json={"role": "ADMIN"}, headers=limited
        ).status_code
        == 403
    )
    assert gateway.get("/alerts", headers=limited).status_code == 403
    response = gateway.post(
        "/login",
        data={"email": "admin@example.org", "password": "admin-change-me-2026"},
    )
    assert response.status_code == 200, response.text
    for page in ("employees", "duty", "incidents", "policies", "alerts", "account"):
        r = gateway.get("/ui/" + page)
        assert r.status_code == 200, (page, r.text)
    assert (
        gateway.post(
            "/ui/action/schedule-create",
            data={"title": "x", "start_date": "2026-01-01", "end_date": "2026-12-31"},
        ).status_code
        == 403
    )
    from application.gateway import csrf

    cookie = gateway.cookies.get("session")
    r = gateway.post(
        "/ui/action/schedule-create",
        data={
            "csrf": csrf(cookie),
            "title": "График",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        },
    )
    assert r.status_code == 200, r.text
    incident = gateway.post(
        "/incidents",
        json={
            "source": "test",
            "error_code": "1",
            "title": "Проверка",
            "severity": "INFO",
        },
        headers=headers,
    )
    assert incident.status_code == 201, incident.text
    # Calls are obtained from another service; mock only that empty response.
    from application import gateway as module

    old = module.remote
    module.remote = (
        lambda service, method, path, data=None, actor=None: []
        if service == "telephony"
        else old(service, method, path, data, actor)
    )
    try:
        detail = gateway.get("/ui/incidents/" + incident.json()["id"])
        assert detail.status_code == 200, detail.text
    finally:
        module.remote = old


def test_manager_cannot_change_admin_or_create_admin(gateway, employee):
    headers = admin_headers(gateway)
    created = gateway.post(
        "/employees", json={**employee, "role": "MANAGER"}, headers=headers
    ).json()
    token = gateway.post(
        "/auth/login",
        json={"email": employee["email"], "password": employee["password"]},
    ).json()["access_token"]
    manager = {"Authorization": "Bearer " + token}
    admins = [
        e
        for e in gateway.get("/employees", headers=headers).json()
        if e["role"] == "ADMIN"
    ]
    assert (
        gateway.patch(
            "/employees/" + admins[0]["id"],
            json={"password": "another-password"},
            headers=manager,
        ).status_code
        == 403
    )
    assert (
        gateway.post(
            "/employees",
            json={
                **employee,
                "email": "evil@example.org",
                "role": "ADMIN",
                "work_phone": "+73439999991",
                "mobile_phone": "+79009999991",
                "sip_extension": "1234",
            },
            headers=manager,
        ).status_code
        == 403
    )
