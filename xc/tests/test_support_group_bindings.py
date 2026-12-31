from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.application.support_group_bindings as service
from app.db.bootstrap.orm_tables import table_group
from app.db.models import SupportGroupBinding, SupportGroupNameBinding, Tenant, User
import app.fastapi_routes.support_group_binding_routes as routes


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        for table in (User, Tenant, SupportGroupBinding, SupportGroupNameBinding):
            table.__table__.create(engine)
        with Session(engine) as db:
            db.add_all([
                User(id=10, username="seller", password="", tenant_id=1, is_active=True, tier="admin"),
                User(id=20, username="seller2", password="", tenant_id=2, is_active=True, tier="admin"),
                User(id=30, username="buyer", password="", tenant_id=3, is_active=True, tier="enterprise", market_user_id=300),
                User(id=40, username="other", password="", tenant_id=4, is_active=True, tier="enterprise", market_user_id=400),
            ])
            db.flush()
            db.add_all([
                Tenant(id=1, code="s1", owner_user_id=10, is_active=True),
                Tenant(id=2, code="s2", owner_user_id=20, is_active=True),
                Tenant(id=3, code="b1", owner_user_id=30, is_active=True),
                Tenant(id=4, code="b2", owner_user_id=40, is_active=True),
            ])
            db.commit()
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def scope():
    return service.SupportScope(1, 10, service.CustomerIdentity(3, 30, 300))


@pytest.fixture
def group():
    return service.VerifiedGroupReference("wechat", "synthetic-group-A", 1)


def test_bootstrap_registration():
    group = table_group("enterprise_cognition", lambda model: model.__table__)
    assert SupportGroupBinding.__table__ in group.tables
    assert SupportGroupNameBinding.__table__ in group.tables
    engine = create_engine("sqlite://")
    try:
        SupportGroupBinding.__table__.create(engine)
        assert inspect(engine).has_table("support_group_bindings")
    finally:
        engine.dispose()


def test_business_relation(engine, scope, group):
    with Session(engine) as db:
        second = service.VerifiedGroupReference("wechat", "synthetic-group-B", 1)
        row = service.bind(db, scope, group)
        assert row.active and row.revision == 1
        assert service.bind(db, scope, group).id == row.id
        assert service.bind(db, scope, second).id != row.id
        assert len(service.list_active(db, scope)) == 2
        for candidate in (
            service.SupportScope(1, 20, scope.customer),
            service.SupportScope(2, 20, scope.customer),
            service.SupportScope(1, 10, service.CustomerIdentity(3, 40, 400)),
            service.SupportScope(1, 10, service.CustomerIdentity(3, 30, 400)),
            service.SupportScope(1, 10, service.CustomerIdentity(4, 40, 400)),
        ):
            with pytest.raises(service.BindingConflict):
                service.bind(db, candidate, group)
        assert not service.revoke(db, scope, group, expected_revision=2)
        assert service.revoke(db, scope, group, expected_revision=1)
        assert not service.revoke(db, scope, group, expected_revision=1)
        assert len(service.list_active(db, scope)) == 1
        with pytest.raises(service.BindingConflict):
            service.bind(db, scope, group)
        db.commit()


@pytest.fixture
def client_and_app(engine, monkeypatch):
    import app.application.desktop_admin_gate as desktop_admin_gate
    import app.application.session_account_meta as session_account_meta
    import app.fastapi_routes.xcmax_admin_auth as xcmax_admin_auth
    import app.infrastructure.auth.dependencies as dependencies

    @contextmanager
    def host_db():
        with Session(engine) as db:
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    def actor(req):
        if req.headers.get("x-synthetic-admin") != "test":
            from fastapi import HTTPException
            raise HTTPException(401)
        return SimpleNamespace(id=10, tenant_id=1)

    def metadata(request_sid):
        # Test-only session facts; no real session is read.
        return {"local_user_id": 99 if request_sid == "wrong-owner" else 10, "impersonating_market_user_id":
                30 if request_sid == "impersonation" else None}

    monkeypatch.setattr(routes, "get_host_db", host_db)
    monkeypatch.setattr(routes, "get_logged_in_user", actor)
    monkeypatch.setattr(dependencies, "get_logged_in_user", actor)
    monkeypatch.setattr(dependencies, "session_id_from_request", lambda req: req.headers.get("x-synthetic-session", "test"))
    monkeypatch.setattr(desktop_admin_gate, "is_desktop_runtime", lambda: True)
    monkeypatch.setattr(desktop_admin_gate, "verified_console_read", lambda req: req.headers.get("x-synthetic-admin") == "test")
    monkeypatch.setattr(session_account_meta, "load_session_account_meta", metadata)
    # Isolate the live guard from the unrelated misc/router import graph;
    # the earlier desktop proof check, user binding and non-impersonation
    # checks are real. The nested market gate is represented by its result.
    monkeypatch.setattr(xcmax_admin_auth, "require_market_admin_session", lambda req: None
        if req.headers.get("x-synthetic-admin") == "test"
        else JSONResponse({"success": False}, status_code=403))
    # Preserve and invoke actual live guard and its desktop proof check.
    assert routes.require_live_market_admin_session is xcmax_admin_auth.require_live_market_admin_session

    app = FastAPI()
    app.include_router(routes.router, prefix="/api/xcmax")
    with TestClient(app) as client:
        yield client, app


def test_http_guard_and_binding(client_and_app):
    client, app = client_and_app
    h = {"x-synthetic-admin": "test"}
    url = "/api/xcmax/admin/support-groups/30"
    group = {"stable_group_id": "synthetic-group-A"}
    assert client.post(url, json=group).status_code == 403
    assert client.post(url, headers={**h, "x-synthetic-session": "impersonation"}, json=group).status_code == 403
    assert client.post(url, headers={**h, "x-synthetic-session": "wrong-owner"}, json=group).status_code == 401
    assert client.post(url, headers=h, json=group).status_code == 503
    assert client.get(url, headers=h).json()["groups"] == []
    app.state.approved_support_group_resolver = lambda tenant, stable: (
        service.VerifiedGroupReference("wechat", stable, tenant)
        if stable in {"synthetic-group-A", "synthetic-group-B"} else None
    )
    assert client.post(url, headers=h, json={"stable_group_id": "Display name"}).status_code == 404
    assert client.post(url, headers=h, json={**group, "grant_chat": True}).status_code == 422
    r = client.post(url, headers=h, json=group)
    assert r.status_code == 200, r.text
    assert client.post(url, headers=h, json=group).json() == r.json()
    assert client.post(url, headers=h, json={"stable_group_id": "synthetic-group-B"}).status_code == 200
    assert len(client.get(url, headers=h).json()["groups"]) == 2
    assert client.post("/api/xcmax/admin/support-groups/40", headers=h, json=group).status_code == 409
    assert client.get("/api/xcmax/admin/support-groups/40", headers=h).json()["groups"] == []
    assert client.request("DELETE", url, headers=h, json={**group, "expected_revision": 2}).status_code == 409
    assert client.request("DELETE", url, headers=h, json={**group, "expected_revision": 1}).status_code == 200
    assert client.request("DELETE", url, headers=h, json={**group, "expected_revision": 1}).status_code == 409
    assert len(client.get(url, headers=h).json()["groups"]) == 1
    assert client.post(url, headers=h, json=group).status_code == 409


def test_market_identity_and_verified_directory(client_and_app):
    client, app = client_and_app
    h = {"x-synthetic-admin": "test"}
    url = "/api/xcmax/admin/support-groups/market-users/300/selection"
    assert client.get(url).status_code == 403
    # Local user ID is not the market account ID; neither nickname nor guess.
    assert client.get("/api/xcmax/admin/support-groups/market-users/30/selection", headers=h).status_code == 409
    result = client.get(url, headers=h)
    assert result.status_code == 200
    missing = result.json()
    assert missing["owner_id"] == 30 and missing["customer_tenant_id"] == 3
    assert missing["directory_available"] is False and missing["candidates"] == []
    app.state.approved_support_group_resolver = lambda tenant, group: (
        service.VerifiedGroupReference("wechat", group, tenant) if group == "synthetic-group-A" else None
    )
    app.state.approved_support_group_directory = lambda tenant: [
        routes.ApprovedDirectoryEntry(service.VerifiedGroupReference("wechat", "synthetic-group-A", tenant), "Synthetic name"),
    ]
    selected = client.get(url, headers=h).json()
    assert selected["directory_available"] is True
    assert selected["candidates"] == [{"stable_group_id": "synthetic-group-A", "display_name": "Synthetic name"}]
    assert selected["groups"] == []
    target = f"/api/xcmax/admin/support-groups/{selected['owner_id']}"
    assert client.post(target, headers=h, json={"stable_group_id": "Synthetic name"}).status_code == 404
    assert client.post(target, headers=h, json={"stable_group_id": "synthetic-group-A"}).status_code == 200
    assert len(client.get(url, headers=h).json()["groups"]) == 1
    # No enterprise WeChat, wrong support tenant, missing stable ref, duplicate reference.
    bad_entries = [
        [routes.ApprovedDirectoryEntry(service.VerifiedGroupReference("wecom", "external", 1), "Wrong provider")],
        [routes.ApprovedDirectoryEntry(service.VerifiedGroupReference("wechat", "external", 2), "Wrong tenant")],
        [routes.ApprovedDirectoryEntry(service.VerifiedGroupReference("wechat", "", 1), "No stable ref")],
        [routes.ApprovedDirectoryEntry(service.VerifiedGroupReference("wechat", "same", 1), "A"),
         routes.ApprovedDirectoryEntry(service.VerifiedGroupReference("wechat", "same", 1), "B")],
    ]
    for entries in bad_entries:
        app.state.approved_support_group_directory = lambda tenant, entries=entries: entries
        assert client.get(url, headers=h).status_code == 503


def test_ambiguous_market_identity_reports_conflict(client_and_app, monkeypatch):
    from sqlalchemy.exc import MultipleResultsFound

    client, _ = client_and_app

    class Ambiguous:
        def scalars(self, _query):
            return self

        def one_or_none(self):
            raise MultipleResultsFound()

    @contextmanager
    def ambiguous_host_db():
        yield Ambiguous()

    monkeypatch.setattr(routes, "get_host_db", ambiguous_host_db)
    response = client.get("/api/xcmax/admin/support-groups/market-users/300/selection", headers={"x-synthetic-admin": "test"})
    assert response.status_code == 409
    assert "不唯一" in response.json()["detail"]

def test_explicit_name_note_without_directory_never_manufactures_stable_id(client_and_app):
    client, app = client_and_app
    h = {"x-synthetic-admin": "test"}
    target = "/api/xcmax/admin/support-groups/30/confirmed-name"
    selection = "/api/xcmax/admin/support-groups/market-users/300/selection"
    name = "Synthetic ordinary group"
    valid = {"group_name": name, "confirmed": True}
    assert client.post(target, json=valid).status_code == 403
    assert client.post(target, headers=h, json={**valid, "confirmed": False}).status_code == 409
    assert client.post(target, headers=h, json={**valid, "stable_group_id": "invented"}).status_code == 422
    assert client.post(target, headers=h, json={**valid, "group_name": name + " "}).status_code == 409
    assert client.post(target, headers=h, json={**valid, "provider": "wecom"}).status_code == 422
    created = client.post(target, headers=h, json=valid)
    assert created.status_code == 200
    note = created.json()["group"]
    assert note["reference_method"] == "user_confirmed_name"
    assert note["group_name"] == name and "stable_group_id" not in note
    assert note["provider"] == "wechat" and note["confirmed_by_actor_id"] == 10
    assert client.post(target, headers=h, json=valid).json() == created.json()
    data = client.get(selection, headers=h).json()
    assert data["directory_available"] is False and data["candidates"] == [] and data["groups"] == []
    assert data["name_groups"] == [note]
    assert client.post("/api/xcmax/admin/support-groups/40/confirmed-name", headers=h, json=valid).status_code == 409
    assert client.request("DELETE", target, headers=h, json={"group_name": name, "expected_revision": 2}).status_code == 409
    assert client.request("DELETE", target, headers=h, json={"group_name": name, "expected_revision": 1}).status_code == 200
    assert client.get(selection, headers=h).json()["name_groups"] == []


def test_ordinary_group_exact_unique_name_preflight_is_not_a_grant():
    name = "Synthetic ordinary group"
    reference = service.VerifiedNameObservation("wechat", name, 1, True)
    def preflight(items):
        return service.unique_confirmed_name_observation(name, items, support_tenant_id=1)
    assert preflight([reference])
    assert not preflight([reference, reference])
    assert not preflight([])
    assert not preflight([service.VerifiedNameObservation("wechat", name.lower(), 1, True)])
    assert not preflight([service.VerifiedNameObservation("wechat", name + " renamed", 1, True)])
    assert not preflight([service.VerifiedNameObservation("wecom", name, 1, True)])
    assert not preflight([service.VerifiedNameObservation("wechat", name, 2, True)])
    assert not preflight([service.VerifiedNameObservation("wechat", name, 1, False)])
    assert not preflight([name])
