"""管理端直接发送定制员工到指定账号。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _send_selected(uid, mod, **kwargs):
    from app.application import admin_custom_employee_delivery as sends
    pack = next(row for row in sends.installed_custom_employee_packs() if row["id"] == mod)
    return sends.send_custom_employee(uid, mod, expected_version=pack["version"],
                                      expected_payload_sha256=pack["payload_sha256"], **kwargs)


def _prepare_admin_send_env(monkeypatch, tmp_path):
    from app.application import admin_custom_employee_delivery as sends
    from app.application import private_mod_delivery_state as states
    from app.mod_sdk import tenant_employee_packs as packs

    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    monkeypatch.setattr(packs, "_record_path", lambda: tmp_path / "tenant_employee_packs.json")
    monkeypatch.setattr(states, "_state_path", lambda: tmp_path / "private_delivery_state.json")
    # Exercise the real registry using a synthetic, installed metadata fixture.
    # Do not rely on a customer's packaged accounting source or host data.
    from app.infrastructure.mods import employee_registry

    mods_root = tmp_path / "mods"
    pack = mods_root / "_employees" / "wuxinghua-accountant"
    pack.mkdir(parents=True)
    (pack / "manifest.json").write_text(
        json.dumps({
            "id": "wuxinghua-accountant", "name": "Synthetic accounting employee",
            "version": "1.0.0", "artifact": "employee_pack", "scope": "global",
            "public_listing": False,
            "employee": {"id": "wuxinghua-accountant", "label": "Synthetic accounting employee"},
            "workflow_employees": [{"id": "wuxinghua-accountant", "label": "Synthetic accounting employee"}],
        }),
        encoding="utf-8",
    )
    registry = employee_registry.EmployeeRegistry(str(mods_root))
    monkeypatch.setattr(employee_registry, "get_employee_registry", lambda *_args: registry)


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
    )
    from app.application.private_mod_delivery_state import account_projects, account_scope
    from app.db.models.user import Session as UserSession
    from app.enterprise.mod_entitlements import _session_row_db_context
    from app.enterprise.private_delivery_binding import load_session_private_delivery_binding
    from app.mod_sdk.tenant_employee_packs import tenant_owned_pack_ids
    from tests.conftest import _PYTEST_DATABASE_URL
    from sqlalchemy import create_engine

    _prepare_admin_send_env(monkeypatch, tmp_path)
    result = _send_selected(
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

    # Real live-admin gate with isolated authentication boundary fixture.
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.application import session_account_meta, desktop_admin_gate
    from app.infrastructure.auth import dependencies

    meta = {"local_user_id": 55, "account_kind": "admin", "market_is_admin": True,
            "username": "synthetic-actual-sender"}
    monkeypatch.setattr(desktop_admin_gate, "is_desktop_runtime", lambda: False)
    monkeypatch.setattr(dependencies, "get_logged_in_user",
                        lambda request: SimpleNamespace(id=55) if request.headers.get("x-test-session")
                        else (_ for _ in ()).throw(HTTPException(401)))
    monkeypatch.setattr(dependencies, "session_id_from_request", lambda request: request.headers.get("x-test-session"))
    monkeypatch.setattr(session_account_meta, "load_session_account_meta", lambda *_args, **_kw: meta)
    monkeypatch.setattr("app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                        lambda request: request.headers.get("x-test-session"))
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

    endpoint = "/api/xcmax/admin/market/users/9161/private-delivery/send-employee"
    selection = {"mod_id": target["id"], "username": username,
                 "expected_version": target["version"], "expected_payload_sha256": target["payload_sha256"]}
    assert client.post(endpoint, json=selection).status_code == 401
    client.headers["x-test-session"] = "synthetic-valid"
    meta["market_is_admin"] = False
    assert client.post(endpoint, json=selection).status_code == 403
    meta["market_is_admin"] = True
    meta["local_user_id"] = 56
    assert client.post(endpoint, json=selection).status_code == 401
    meta["local_user_id"] = 55
    meta["impersonating_market_user_id"] = 9161
    assert client.post(endpoint, json=selection).status_code == 403
    meta.pop("impersonating_market_user_id")
    assert client.post(endpoint, json={**selection, "sent_by": "forged"}).status_code == 400
    assert client.post(endpoint, json={"mod_id": target["id"], "username": username}).status_code == 400
    manifest = tmp_path / "mods/_employees/wuxinghua-accountant/manifest.json"
    original = manifest.read_text()
    for update in ({"version": "1.0.1"}, {"name": "different same-version payload"}):
        manifest.write_text(json.dumps({**json.loads(original), **update}))
        assert client.post(endpoint, json=selection).status_code == 400
        assert not (tmp_path / "assignments.json").exists()
    manifest.write_text(original)
    sent = client.post(
        "/api/xcmax/admin/market/users/9161/private-delivery/send-employee",
        json={"mod_id": "wuxinghua-accountant", "username": username, "note": "route test", "expected_version": target["version"], "expected_payload_sha256": target["payload_sha256"]},
    )
    assert sent.status_code == 200
    assert sent.json()["data"]["delivered"] is True
    assert sent.json()["data"]["assignment"]["sent_by"] == "synthetic-actual-sender"
    assert client.post(endpoint, json={**selection, "username": "wrong-user"}).status_code == 404
    replay = client.post(endpoint, json=selection)
    assert replay.status_code == 200 and replay.json()["data"]["idempotent"] is True

    listed_after = client.get(
        f"/api/xcmax/admin/market/users/9161/private-delivery/employees?username={username}"
    )
    target_after = next(
        row for row in listed_after.json()["data"]["employees"] if row["id"] == "wuxinghua-accountant"
    )
    assert target_after["sent"] is True
    assert target_after["sent_record"]["delivery_status"] == "delivered"
    assert target_after["sent_record"]["completion"]["version"] == target_after["version"]


def test_send_requires_local_target_account(monkeypatch, tmp_path):
    from app.application.admin_custom_employee_delivery import (
        list_admin_employee_assignments,
    )

    _prepare_admin_send_env(monkeypatch, tmp_path)
    with pytest.raises(LookupError, match="目标市场账号映射不存在或不唯一，停止发送"):
        _send_selected(999999, "wuxinghua-accountant", username="not-local-user")
    assert list_admin_employee_assignments(999999) == []


@pytest.mark.asyncio
async def test_admin_private_delivery_projection_includes_admin_sent_employee(
    monkeypatch, tmp_path, admin_send_target
):
    from unittest.mock import AsyncMock

    from app.fastapi_routes import xcmax_private_delivery_admin_routes as routes

    _prepare_admin_send_env(monkeypatch, tmp_path)
    _send_selected(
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


@pytest.mark.parametrize(
    ("node_status", "ledger_version", "proof_version", "expected"),
    [
        ("delivered", "1", "1", "delivered"),
        ("rework", "1", "1", "rework"),
        ("testing", "1", "1", "testing"),
        ("delivered", "0", "1", "delivered"),
        ("delivered", "1", "0", "unknown"),
        ("delivered", "1", None, "unknown"),
        (None, "1", "1", "unknown"),
    ],
)
def test_admin_employee_receipts_are_customer_and_node_specific(
    monkeypatch, tmp_path, node_status, ledger_version, proof_version, expected
):
    from app.application import admin_custom_employee_delivery as sends
    from app.application import private_mod_delivery_state as states
    from app.fastapi_routes import xcmax_private_delivery_admin_routes as routes

    monkeypatch.setattr("app.fastapi_routes.xcmax_admin._require_market_admin_session", lambda request: None)
    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    monkeypatch.setattr(states, "_state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(
        sends,
        "installed_custom_employee_packs",
        lambda: [{"id": "pack", "version": "2", "payload_sha256": "a" * 64, "employees": [{"id": "node"}]}],
    )
    receipt = {"market_user_id": 1, "username": "shop", "mod_id": "pack", "version": "1",
               "attempt_id": "attempt", "employee_id": "node"}
    if proof_version is not None:
        receipt["completion"] = {
            "market_user_id": 1, "mod_id": "pack", "employee_id": "node",
            "version": proof_version, "attempt_id": "attempt", "status": "delivered",
            "completed_at": "2026-12-31",
        }
    sends._write_assignments([
        receipt,
        {"market_user_id": 2, "username": "shop", "mod_id": "pack", "version": "9"},
    ])
    project = {
        "mod_id": "pack",
        "last_seen_version": ledger_version,
        "tracks": {"employees": {"nodes": {"node": {"status": node_status}}}},
    }
    states._write_state({"accounts": {"market:1": {"projects": {"pack": project}}}})
    before = [path.read_bytes() for path in (states._state_path(), sends._assignments_path())]
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    url = "/api/xcmax/admin/market/users/{}/private-delivery/employees?username=shop"
    assert client.get(url.format(0)).status_code == 400
    assert client.get(url.format(3)).json()["data"]["assignments"] == []
    data = client.get(url.format(1)).json()["data"]
    assert len(data["assignments"]) == 1
    employee = data["employees"][0]
    assert employee["sent"] is True and employee["version"] == "2"
    assert employee["sent_record"] == data["assignments"][0]
    assert employee["sent_record"]["market_user_id"] == 1
    assert employee["sent_record"]["version"] == "1"
    assert employee["sent_record"]["delivery_status"] == expected
    monkeypatch.setattr(sends, "installed_custom_employee_packs", lambda: [])
    history = client.get(url.format(1)).json()["data"]
    assert history["employees"] == []
    assert history["assignments"][0]["delivery_status"] == expected
    assert before == [path.read_bytes() for path in (states._state_path(), sends._assignments_path())]



@pytest.mark.parametrize("corrupt", ["not json", '{"assignments":{}}', '{"assignments":[42]}'])
def test_admin_employee_receipts_fail_closed_on_corruption(monkeypatch, tmp_path, corrupt):
    from app.application import admin_custom_employee_delivery as sends
    from app.fastapi_routes import xcmax_private_delivery_admin_routes as routes

    monkeypatch.setattr("app.fastapi_routes.xcmax_admin._require_market_admin_session", lambda request: None)
    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    sends._assignments_path().write_text(corrupt)
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    result = client.get("/api/xcmax/admin/market/users/1/private-delivery/employees")
    assert result.status_code == 503
    assert sends._assignments_path().read_text() == corrupt


@pytest.mark.parametrize("status", ["delivered", "testing", "exception"])
def test_admin_employee_receipts_record_only_completed_attempt(monkeypatch, tmp_path, status):
    from app.application import admin_custom_employee_delivery as sends
    from app.mod_sdk import tenant_employee_packs as packs

    _prepare_admin_send_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    monkeypatch.setattr(sends, "installed_custom_employee_packs",
                        lambda: [{"id": "pack", "version": "2", "payload_sha256": "a" * 64, "employees": [{"id": "node"}]}])
    def grant(*args):
        return {"local_user_ids": [1], "local_usernames": ["shop"], "updated_sessions": 1}
    monkeypatch.setattr(sends, "_grant_local_sessions", grant)
    monkeypatch.setattr(packs, "mark_tenant_owned_pack", lambda mod: None)

    def advance(*args):
        # The assignment exists before the transition but is not yet a completion.
        assert "completion" not in sends._read_assignments(strict=True)[0]
        if status == "exception":
            raise RuntimeError("transition failed")
        return {"scope": "market:1", "node_id": "node", "status": status}

    monkeypatch.setattr(sends, "_advance_employee_track", advance)
    if status == "exception":
        with pytest.raises(RuntimeError):
            _send_selected(1, "pack")
    else:
        result = _send_selected(1, "pack")
        assert result["delivered"] == (status == "delivered")
    row = sends._read_assignments(strict=True)[0]
    if status == "delivered":
        completion = row["completion"]
        assert completion["version"] == "2" and completion["employee_id"] == "node"
        assert completion["market_user_id"] == 1 and completion["mod_id"] == "pack"
        assert completion["attempt_id"] == row["attempt_id"]
    else:
        assert "completion" not in row



def test_admin_employee_receipts_no_duplicate_or_uncertain_replay(monkeypatch, tmp_path):
    from app.application import admin_custom_employee_delivery as sends
    from app.application import private_mod_delivery_state as states
    from app.mod_sdk import tenant_employee_packs as packs
    from unittest.mock import Mock

    _prepare_admin_send_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    monkeypatch.setattr(states, "_state_path", lambda: tmp_path / "state.json")
    pack = {"id": "pack", "version": "1", "payload_sha256": "a" * 64, "employees": [{"id": "node"}]}
    monkeypatch.setattr(sends, "installed_custom_employee_packs", lambda: [pack])
    grant = Mock(return_value={"local_user_ids": [1], "local_usernames": ["shop"], "updated_sessions": 1})
    monkeypatch.setattr(sends, "_grant_local_sessions", grant)
    monkeypatch.setattr(packs, "mark_tenant_owned_pack", lambda mod: None)

    def advance(*args):
        states._write_state({"accounts": {"market:1": {"projects": {"pack": {
            "mod_id": "pack", "tracks": {"employees": {"nodes": {"node": {"status": "delivered"}}}},
        }}}}})
        return {"scope": "market:1", "node_id": "node", "status": "delivered"}

    monkeypatch.setattr(sends, "_advance_employee_track", advance)
    monkeypatch.setattr(sends, "verified_market_user_id_for_username", lambda name: 1 if name == "shop" else None)
    first = _send_selected(1, "pack")
    replay = _send_selected(1, "pack")
    assert replay["idempotent"] and replay["assignment"]["attempt_id"] == first["assignment"]["attempt_id"]
    assert grant.call_count == 1
    pack["payload_sha256"] = "b" * 64
    with pytest.raises(ValueError):
        _send_selected(1, "pack")
    assert grant.call_count == 1
    pack["payload_sha256"] = "a" * 64
    assert sends.assigned_custom_mod_ids(2, "shop") == set()
    assert sends.assigned_custom_mod_ids(username="shop") == set()
    assert sends.assigned_custom_mod_ids(1) == {"pack"}
    pack["version"] = "2"
    grant.side_effect = sends._TargetMappingRejected("wrong identity")
    with pytest.raises(LookupError):
        _send_selected(1, "pack")
    assert sends._read_assignments(strict=True)[0]["attempt_id"] == first["assignment"]["attempt_id"]
    grant.side_effect = None
    assert _send_selected(1, "pack")["delivered"]
    assert grant.call_count == 3
    pack["version"] = "1"
    with pytest.raises(ValueError):
        _send_selected(1, "pack")
    pack["version"] = "3"
    grant.side_effect = RuntimeError("grant failure")
    with pytest.raises(RuntimeError):
        _send_selected(1, "pack")
    grant.side_effect = None
    with pytest.raises(ValueError):
        _send_selected(1, "pack")
    assert grant.call_count == 4
    assert sends._read_assignments(strict=True)[0]["reserved"]


def test_admin_employee_receipts_identity_no_username_fallback(monkeypatch, tmp_path):
    import sys
    import types
    from contextlib import contextmanager
    from sqlalchemy import create_engine, Integer, String, Text
    from sqlalchemy.orm import DeclarativeBase, mapped_column, Session
    from app.application import admin_custom_employee_delivery as sends

    class Base(DeclarativeBase):
        pass
    class User(Base):
        __tablename__ = "users"
        id = mapped_column(Integer, primary_key=True)
        market_user_id = mapped_column(Integer)
        username = mapped_column(String)
    class UserSession(Base):
        __tablename__ = "sessions"
        id = mapped_column(Integer, primary_key=True)
        user_id = mapped_column(Integer)
        market_user_id = mapped_column(Integer)
        entitled_mod_ids_json = mapped_column(Text)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([User(id=1, market_user_id=11, username="a"), User(id=2, market_user_id=22, username="b"),
                    UserSession(id=1, user_id=1, market_user_id=11, entitled_mod_ids_json="[]"),
                    UserSession(id=2, user_id=2, market_user_id=22, entitled_mod_ids_json="[]")])
        db.commit()

    @contextmanager
    def db_context():
        with Session(engine) as db:
            yield db

    users = types.ModuleType("app.db.models.user")
    users.User, users.Session = User, UserSession
    entitlements = types.ModuleType("app.enterprise.mod_entitlements")
    entitlements._session_row_db_context = db_context
    monkeypatch.setitem(sys.modules, users.__name__, users)
    monkeypatch.setitem(sys.modules, entitlements.__name__, entitlements)
    for uid, name in [(11, "b"), (99, "b")]:
        with pytest.raises(LookupError):
            sends._grant_local_sessions("pack", uid, name)
    assert sends.verified_market_user_id_for_username("a") == 11
    assert sends.verified_market_user_id_for_username("b") == 22
    assert sends.verified_market_user_id_for_username("unmapped") is None
    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    sends._write_assignments([{"market_user_id": 11, "username": "old-name", "mod_id": "pack"}])
    from app.enterprise.account_mod_binding import augment_entitled_client_mod_ids_for_username
    assert augment_entitled_client_mod_ids_for_username("a", {"base"}) == {"base", "pack"}
    assert augment_entitled_client_mod_ids_for_username("b", {"base"}) == {"base"}
    assert augment_entitled_client_mod_ids_for_username("unmapped", {"base"}) == {"base"}
    assert sends._grant_local_sessions("pack", 11, "a")["updated_sessions"] == 1
    with Session(engine) as db:
        assert db.get(UserSession, 1).entitled_mod_ids_json == '["pack"]'
        assert db.get(UserSession, 2).entitled_mod_ids_json == '[]'
        db.add(User(id=3, market_user_id=11, username="c"))
        db.commit()
    with pytest.raises(LookupError):
        sends._grant_local_sessions("another", 11, "a")
    assert sends.verified_market_user_id_for_username("a") is None
    assert augment_entitled_client_mod_ids_for_username("a", {"base"}) == {"base"}
    engine.dispose()



def test_admin_employee_receipts_identity_rejection_releases_reservation(monkeypatch, tmp_path):
    from app.application import admin_custom_employee_delivery as sends
    from app.mod_sdk import tenant_employee_packs as packs
    from unittest.mock import Mock

    _prepare_admin_send_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sends, "_assignments_path", lambda: tmp_path / "assignments.json")
    monkeypatch.setattr(sends, "installed_custom_employee_packs",
                        lambda: [{"id": "pack", "version": "1", "payload_sha256": "a" * 64, "employees": [{"id": "node"}]}])
    grant = Mock(side_effect=[sends._TargetMappingRejected("wrong identity"),
                              {"local_user_ids": [1], "local_usernames": ["right"], "updated_sessions": 1}])
    monkeypatch.setattr(sends, "_grant_local_sessions", grant)
    own = Mock()
    monkeypatch.setattr(packs, "mark_tenant_owned_pack", own)
    monkeypatch.setattr(sends, "_advance_employee_track",
                        lambda *args: {"scope": "market:1", "node_id": "node", "status": "delivered"})
    with pytest.raises(LookupError):
        _send_selected(1, "pack", username="wrong")
    assert sends._read_assignments(strict=True) == []
    own.assert_not_called()
    assert _send_selected(1, "pack", username="right")["delivered"]
    assert grant.call_count == 2
