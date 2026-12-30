from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from modstore_server import employee_trial_quota as quota
from modstore_server import market_employee_trial_api as route
from modstore_server.db.billing import EmployeeTrialAttempt, EmployeeTrialBucket
from modstore_server.db.catalog import CatalogItem
from modstore_server.db.identity import User


def request(ip="198.51.100.3", headers=()):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": list(headers),
            "client": (ip, 1),
            "server": ("test", 80),
            "scheme": "http",
        }
    )


@pytest.fixture
def bind(tmp_path):
    e = create_engine(
        "sqlite:///" + str(tmp_path / "trial.db"),
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    User.__table__.create(e)
    CatalogItem.__table__.create(e)
    EmployeeTrialBucket.__table__.create(e)
    EmployeeTrialAttempt.__table__.create(e)
    yield e
    e.dispose()


def test_guest_cross_employee_refresh_and_forwarded_headers(bind):
    ident = quota.trial_identity(request())
    assert quota.trial_identity(request(headers=[(b"x-forwarded-for", b"203.0.113.9")])) == ident
    for _ in range(5):
        op = quota.reserve_trial(bind, ident, None)
        quota.finish_trial(bind, ident, op, success=True)
    assert quota.quota_status(bind, ident)["remaining"] == 0
    with pytest.raises(HTTPException) as exc:
        quota.reserve_trial(bind, ident, None)
    assert exc.value.status_code == 429
    assert quota.quota_status(bind, quota.trial_identity(request("198.51.100.4")))["remaining"] == 5


def test_atomic_race(bind):
    ident = quota.trial_identity(request())

    def work(_):
        try:
            return quota.reserve_trial(bind, ident, None)
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(work, range(12)))
    assert len([x for x in results if isinstance(x, str)]) == 5
    assert results.count(429) == 7


def test_failure_and_duplicate_and_expiry(bind):
    ident = quota.trial_identity(request())
    t = datetime(2026, 12, 29, tzinfo=UTC)
    operation = str(uuid4())
    op = quota.reserve_trial(bind, ident, operation, now=t)
    assert quota.quota_status(bind, ident, now=t)["remaining"] == 4
    quota.finish_trial(bind, ident, op, success=False, now=t)
    assert quota.quota_status(bind, ident, now=t)["remaining"] == 5
    with pytest.raises(HTTPException) as exc:
        quota.reserve_trial(bind, ident, operation, now=t)
    assert exc.value.status_code == 409
    op2 = quota.reserve_trial(bind, ident, None, now=t)
    late = t + timedelta(minutes=6)
    assert quota.quota_status(bind, ident, now=late)["remaining"] == 5
    with pytest.raises(HTTPException):
        quota.finish_trial(bind, ident, op2, success=True, now=late)


def test_failure_rate_limits(bind):
    ident = quota.trial_identity(request())
    for _ in range(8):
        op = quota.reserve_trial(bind, ident, None)
        quota.finish_trial(bind, ident, op, success=False)
    with pytest.raises(HTTPException) as exc:
        quota.reserve_trial(bind, ident, None)
    assert exc.value.status_code == 429
    assert quota.quota_status(bind, ident)["remaining"] == 5


def test_enterprise_day_boundary_and_auth(bind, monkeypatch):
    current = User(
        id=8,
        username="synthetic",
        password_hash="test",
        is_enterprise=True,
        enterprise_subject_id="test-subject",
        enterprise_verified_at=datetime.now(UTC),
        enterprise_verification_sha256="x" * 64,
        account_state="active",
    )
    monkeypatch.setattr(quota, "get_current_user", lambda **_: current)
    req = request(headers=[(b"authorization", b"Bearer fixture")])
    t = datetime(2026, 12, 29, 15, 59, tzinfo=UTC)
    ident = quota.trial_identity(req, t)
    assert ident[1:] == (20, "enterprise", "2026-12-30T00:00:00+08:00")
    for n in range(20):
        moment = t - timedelta(minutes=20 - n)
        op = quota.reserve_trial(bind, ident, None, now=moment)
        quota.finish_trial(bind, ident, op, success=True, now=moment)
    assert quota.quota_status(bind, ident, now=t)["remaining"] == 0
    nex = quota.trial_identity(req, t + timedelta(minutes=1))
    assert (
        nex[0] != ident[0]
        and quota.quota_status(bind, nex, now=t + timedelta(minutes=1))["remaining"] == 20
    )
    current.enterprise_verified_at = None
    assert quota.trial_identity(req, t)[1] == 5
    current.account_state = "blocked"
    with pytest.raises(HTTPException) as exc:
        quota.trial_identity(req, t)
    assert exc.value.status_code == 403


def test_http_actual_route_no_external_model(bind, monkeypatch):
    with Session(bind) as db, db.begin():
        db.add_all(
            [
                CatalogItem(
                    pkg_id="public-x",
                    name="test",
                    version="1",
                    artifact="employee_pack",
                    is_public=True,
                    compliance_status="approved",
                ),
                CatalogItem(
                    pkg_id="private-x",
                    name="test",
                    version="1",
                    artifact="employee_pack",
                    is_public=False,
                    compliance_status="approved",
                ),
                CatalogItem(
                    pkg_id="pending-x",
                    name="test",
                    version="1",
                    artifact="employee_pack",
                    is_public=True,
                    compliance_status="pending",
                ),
            ]
        )
    monkeypatch.setattr(route, "market_item_available", lambda *_a, **_k: True)
    monkeypatch.setattr(route, "load_employee_pack", lambda *_: {"manifest": {}})
    monkeypatch.setattr(route, "is_host_foundation_pack", lambda _: False)
    monkeypatch.setattr(route, "is_infrastructure_pkg", lambda _: False)
    import modstore_server.agent_butler_api as api

    monkeypatch.setattr(api, "_resolve_corp_credentials", lambda _: ("fixture", "fixture", "", ""))
    observed = []

    async def fixture_model(*args):
        observed.append(args[0])
        if len(observed) == 1:
            raise HTTPException(504, "fixture timeout")
        return "fixture answer"

    monkeypatch.setattr(route, "_trial_model_response", fixture_model)
    app = FastAPI()
    app.include_router(route.router)

    def dep():
        with Session(bind) as db:
            yield db

    app.dependency_overrides[route.get_db] = dep
    route._TRIAL_TIMES.clear()
    with TestClient(app) as c:
        path = "/api/market/employees/{}/trial-chat"
        payload = {"messages": [{"role": "user", "content": "synthetic"}]}
        assert c.post(path.format("private-x"), json=payload).status_code == 404
        assert c.post(path.format("pending-x"), json=payload).status_code == 404
        assert c.post(path.format("public-x"), json=payload).status_code == 504
        assert c.get("/api/market/employee-trial/quota").json()["quota"]["remaining"] == 5
        for i in range(5):
            r = c.post(path.format("public-x"), json=payload)
            assert r.status_code == 200 and r.json()["quota"]["remaining"] == 4 - i
        assert c.post(path.format("public-x"), json=payload).status_code == 429
        assert len(observed) == 6
        assert (
            c.get("/api/market/employee-trial/quota").headers["cache-control"]
            == "private, no-store"
        )


def test_real_bearer_authentication_db(bind, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from modstore_server import auth_service

    monkeypatch.setenv("MODSTORE_JWT_SECRET", "isolated-test-secret-only-32bytes-never-live")
    monkeypatch.setattr(auth_service, "get_session_factory", lambda: sessionmaker(bind=bind))
    with Session(bind) as db, db.begin():
        db.add_all(
            [
                User(
                    id=81,
                    username="verified",
                    password_hash="fixture",
                    is_enterprise=True,
                    enterprise_subject_id="synthetic-company",
                    enterprise_verified_at=datetime.now(UTC),
                    enterprise_verification_sha256="f" * 64,
                    account_state="active",
                ),
                User(
                    id=82,
                    username="unverified",
                    password_hash="fixture",
                    is_enterprise=True,
                    account_state="active",
                ),
                User(id=83, username="disabled", password_hash="fixture", account_state="blocked"),
            ]
        )
    app = FastAPI()
    app.include_router(route.router)

    def dep():
        with Session(bind) as db:
            yield db

    app.dependency_overrides[route.get_db] = dep
    path = "/api/market/employee-trial/quota"
    with TestClient(app) as c:
        assert c.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401
        for uid, scope, limit in [(81, "enterprise", 20), (82, "guest", 5)]:
            bearer = "Bearer " + auth_service.create_access_token(uid, "synthetic-" + str(uid))
            response = c.get(path, headers={"Authorization": bearer})
            assert response.status_code == 200
            assert (response.json()["quota"]["scope"], response.json()["quota"]["limit"]) == (
                scope,
                limit,
            )
        bearer = "Bearer " + auth_service.create_access_token(83, "disabled")
        assert c.get(path, headers={"Authorization": bearer}).status_code == 403


def test_actual_original_dispatch_contract_rejects_incomplete(monkeypatch):
    import asyncio

    import modstore_server.llm_chat_proxy as proxy

    responses = iter([{"ok": True, "content": "truncated", "finish_reason": "length"}])

    async def fake(*args, **kwargs):
        return next(responses)

    monkeypatch.setattr(proxy, "chat_dispatch", fake)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route._trial_model_response("fixture", "fixture", "", "", [], "public-x"))
    assert exc.value.status_code == 503
