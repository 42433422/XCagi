"""管理端直接发送定制员工到指定账号。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _prepare_admin_send_env(monkeypatch, tmp_path):
    from app.application import admin_custom_employee_delivery as sends
    from app.application import private_mod_delivery_state as states
    from app.mod_sdk import tenant_employee_packs as packs

    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    monkeypatch.setattr(packs, "_record_path", lambda: tmp_path / "tenant_employee_packs.json")
    monkeypatch.setattr(states, "_state_path", lambda: tmp_path / "private_delivery_state.json")


@pytest.fixture
def admin_send_target():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.db_base import Base
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from tests.conftest import _PYTEST_DATABASE_URL

    engine = create_engine(_PYTEST_DATABASE_URL)
    Base.metadata.create_all(engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    username = "wxh-admin-send-test"
    existing = db.query(User).filter(User.username == username).first()
    if existing is None:
        user = User(
            username=username,
            password="x",
            is_active=True,
            tenant_id=1,
            market_user_id=9161,
        )
        db.add(user)
        db.flush()
        user_id = int(user.id)
    else:
        user_id = int(existing.id)
    sid = "sess-admin-send-test"
    db.query(UserSession).filter(UserSession.session_id == sid).delete()
    row = UserSession(
        session_id=sid,
        user_id=user_id,
        expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1),
        market_user_id=9161,
        entitled_mod_ids_json="[]",
    )
    db.add(row)
    db.commit()
    try:
        yield {"user_id": user_id, "username": username, "session_id": sid}
    finally:
        db.query(UserSession).filter(UserSession.session_id == sid).delete()
        db.query(User).filter(User.username == username).delete()
        db.commit()
        db.close()
        engine.dispose()


def test_send_custom_employee_grants_user_and_marks_delivery(monkeypatch, tmp_path, admin_send_target):
    from app.application.admin_custom_employee_delivery import (
        list_admin_employee_assignments,
        send_custom_employee,
    )
    from app.application.private_mod_delivery_state import account_projects, account_scope
    from app.db.models.user import Session as UserSession
    from app.enterprise.mod_entitlements import _session_row_db_context
    from app.enterprise.private_delivery_binding import load_session_private_delivery_binding
    from app.mod_sdk.tenant_employee_packs import tenant_owned_pack_ids
    from tests.conftest import _PYTEST_DATABASE_URL
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    _prepare_admin_send_env(monkeypatch, tmp_path)
    result = send_custom_employee(
        9161,
        "wuxinghua-accountant",
        username=admin_send_target["username"],
        note="管理端测试发送",
    )
    assert result["delivered"] is True
    assert result["tenant_owned"] is True
    assert result["employee_id"] == "wuxinghua-accountant"
    assert result["updated_sessions"] >= 1
    assert "wuxinghua-accountant" in tenant_owned_pack_ids()

    engine = create_engine(_PYTEST_DATABASE_URL)
    with _session_row_db_context() as db:
        row = (
            db.query(UserSession)
            .filter(UserSession.session_id == admin_send_target["session_id"])
            .first()
        )
        assert row is not None
        assert "wuxinghua-accountant" in json.loads(row.entitled_mod_ids_json or "[]")
    engine.dispose()

    binding = load_session_private_delivery_binding(admin_send_target["session_id"])
    assert "wuxinghua-accountant" in (binding.get("mod_ids") or set())
    assignments = list_admin_employee_assignments(9161)
    assert assignments and assignments[0]["mod_id"] == "wuxinghua-accountant"
    projects = account_projects(account_scope(9161, admin_send_target["username"]), ["wuxinghua-accountant"])
    assert projects[0]["tracks"]["employees"]["nodes"]["wuxinghua-accountant"]["status"] == "delivered"


def test_admin_routes_list_and_send_custom_employee(monkeypatch, tmp_path, admin_send_target):
    from app.fastapi_routes import xcmax_private_delivery_admin_routes as routes

    _prepare_admin_send_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "app.fastapi_routes.xcmax_admin._require_market_admin_session", lambda request: None
    )

    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    username = admin_send_target["username"]

    listed = client.get(
        f"/api/xcmax/admin/market/users/9161/private-delivery/employees?username={username}"
    )
    assert listed.status_code == 200
    rows = listed.json()["data"]["employees"]
    target = next((row for row in rows if row["id"] == "wuxinghua-accountant"), None)
    assert target is not None and target["sent"] is False

    sent = client.post(
        "/api/xcmax/admin/market/users/9161/private-delivery/send-employee",
        json={"mod_id": "wuxinghua-accountant", "username": username, "note": "route test"},
    )
    assert sent.status_code == 200
    assert sent.json()["data"]["delivered"] is True

    listed_after = client.get(
        f"/api/xcmax/admin/market/users/9161/private-delivery/employees?username={username}"
    )
    target_after = next(
        row for row in listed_after.json()["data"]["employees"] if row["id"] == "wuxinghua-accountant"
    )
    assert target_after["sent"] is True


def test_send_requires_local_target_account(monkeypatch, tmp_path):
    from app.application.admin_custom_employee_delivery import (
        list_admin_employee_assignments,
        send_custom_employee,
    )

    _prepare_admin_send_env(monkeypatch, tmp_path)
    with pytest.raises(LookupError, match="目标账号未在本机注册"):
        send_custom_employee(999999, "wuxinghua-accountant", username="not-local-user")
    assert list_admin_employee_assignments(999999) == []


@pytest.mark.asyncio
async def test_admin_private_delivery_projection_includes_admin_sent_employee(
    monkeypatch, tmp_path, admin_send_target
):
    from unittest.mock import AsyncMock

    from app.application.admin_custom_employee_delivery import send_custom_employee
    from app.fastapi_routes import xcmax_private_delivery_admin_routes as routes

    _prepare_admin_send_env(monkeypatch, tmp_path)
    send_custom_employee(
        9161,
        "wuxinghua-accountant",
        username=admin_send_target["username"],
    )
    monkeypatch.setattr(
        "app.fastapi_routes.xcmax_admin._require_market_admin_session", lambda request: None
    )
    monkeypatch.setattr(
        "app.fastapi_routes.xcmax_admin._market_admin_proxy",
        AsyncMock(return_value={"mod_ids": []}),
    )
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/admin/market/users/9161/private-delivery",
            "query_string": f"username={admin_send_target['username']}".encode(),
            "headers": [],
        }
    )
    body = await routes.admin_get_user_private_delivery(request, 9161)
    projects = body["data"]["projects"]
    project = next(row for row in projects if row["mod_id"] == "wuxinghua-accountant")
    nodes = project["track_nodes"]["employees"]
    node = next(item for item in nodes if item["id"] == "wuxinghua-accountant")
    assert node["status"] == "delivered"
    assert project["overall_status"] == "delivered"
