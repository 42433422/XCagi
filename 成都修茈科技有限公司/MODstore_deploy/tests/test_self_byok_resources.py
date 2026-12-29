"""Own-account provider metadata: no credential decryption or cross-account rows."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from modstore_server import llm_api
from modstore_server.models import User, UserLlmCredential


@pytest.fixture
def owned_credentials_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def enforce_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    try:
        # The host register listener also enforces foreign keys in a full suite.
        # Build the actual referenced users table and real fixture principals.
        User.__table__.create(engine)
        UserLlmCredential.__table__.create(engine)
        factory = sessionmaker(bind=engine)
        with factory.begin() as db:
            db.add_all(
                User(id=uid, username=f"fixture-owner-{uid}", password_hash="test-only")
                for uid in (1, 2)
            )
        yield engine, factory
    finally:
        engine.dispose()


def test_self_byok_resources_reads_provider_column_only(monkeypatch, owned_credentials_db):
    engine, factory = owned_credentials_db
    with factory.begin() as db:
        db.add_all(
            [
                UserLlmCredential(
                    user_id=1, provider="moonshot", api_key_encrypted="fixture-secret-a"
                ),
                UserLlmCredential(
                    user_id=2, provider="xiaomi", api_key_encrypted="fixture-secret-b"
                ),
                UserLlmCredential(user_id=1, provider="openai", api_key_encrypted=""),
            ]
        )
    observed = []

    @event.listens_for(engine, "before_cursor_execute")
    def read_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            observed.append(statement.partition("FROM")[0])

    monkeypatch.setattr("modstore_server.models.get_session_factory", lambda: factory)

    def forbidden(*_a, **_k):
        raise AssertionError("credential decryption must not be invoked")

    monkeypatch.setattr("modstore_server.llm_key_resolver.decrypt_secret", forbidden)
    app = FastAPI()
    app.include_router(llm_api.router)

    def fixture_user(x_test_account: int | None = Header(None)):
        if x_test_account not in (1, 2):
            raise HTTPException(status_code=401, detail="fixture principal required")
        return SimpleNamespace(id=x_test_account)

    app.dependency_overrides[llm_api._get_current_user] = fixture_user
    client = TestClient(app)
    path = "/api/llm/self/byok-resources"
    assert client.get(path).status_code == 401
    for uid, expected in ((1, "moonshot"), (2, "xiaomi")):
        # A user-supplied alternate identity is not part of this route contract.
        response = client.get(path + "?user_id=99", headers={"x-test-account": str(uid)})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["scope"] == "customer_byok"
        assert result["account_owner_id"] == uid
        assert result["providers"] == [
            {"provider": expected, "quota_status": "unknown", "quota_windows": []}
        ]
        assert "fixture-secret" not in response.text
    assert len(observed) == 2
    assert all("provider" in select and "api_key_encrypted" not in select for select in observed)


def test_customer_mimo_quota_reuses_owner_only_resolution_and_official_monitor(
    monkeypatch, owned_credentials_db
):
    from unittest.mock import AsyncMock, Mock

    _engine, factory = owned_credentials_db
    with factory.begin() as db:
        db.add_all(
            [
                UserLlmCredential(user_id=1, provider="moonshot", api_key_encrypted="fixture-a"),
                UserLlmCredential(user_id=2, provider="xiaomi", api_key_encrypted="fixture-b"),
            ]
        )
    monkeypatch.setattr("modstore_server.models.get_session_factory", lambda: factory)
    resolved = Mock(
        return_value=("fixture-tp-key", "https://token-plan-cn.xiaomimimo.com/v1", "user_override")
    )
    fetch = AsyncMock(
        return_value={
            "source": "xiaomi_token_plan_api",
            "visibility": "exact",
            "remaining_percent": 50,
            "resources": [
                {
                    "resource": "general",
                    "total_credits": 100,
                    "used_credits": 50,
                    "interval_reset_at_ms": 1800000000000,
                }
            ],
        }
    )
    monkeypatch.setattr("modstore_server.llm_key_resolver.resolve_credentials", resolved)
    monkeypatch.setattr("modstore_server.llm_quota_monitor.fetch_xiaomi_token_plan_quota", fetch)
    app = FastAPI()
    app.include_router(llm_api.router)
    app.dependency_overrides[llm_api._get_current_user] = lambda: SimpleNamespace(id=1)
    client = TestClient(app)
    path = "/api/llm/self/byok-resources?include_quota=true"
    assert client.get(path).json()["providers"][0]["provider"] == "moonshot"
    resolved.assert_not_called()
    fetch.assert_not_called()
    app.dependency_overrides[llm_api._get_current_user] = lambda: SimpleNamespace(id=2)
    data = client.get(path).json()
    assert data["providers"][0]["quota"]["remaining_percent"] == 50
    assert "fixture-tp-key" not in str(data)
    assert resolved.call_args.args[1:] == (2, "xiaomi")
    assert resolved.call_args.kwargs == {"user_only": True}
    fetch.assert_awaited_once()
    resolved.return_value = (
        "fixture-platform-key",
        "https://token-plan-cn.xiaomimimo.com/v1",
        "platform",
    )
    assert "quota" not in client.get(path).json()["providers"][0]
    fetch.assert_awaited_once()


def test_kimi_open_api_money_balance_has_no_membership_percent():
    from modstore_server.llm_quota_monitor import parse_moonshot_prepaid_balance

    result = parse_moonshot_prepaid_balance(
        {
            "code": 0,
            "status": True,
            "data": {"available_balance": 12.5, "voucher_balance": 9.25, "cash_balance": 3.25},
        }
    )
    assert result["unit"] == "CNY"
    assert result["amounts"]["available_balance"] == "12.5"
    assert result["remaining_percent"] is None
    assert result["resources"] == []
    assert (
        parse_moonshot_prepaid_balance(
            {
                "code": 0,
                "status": True,
                "data": {"available_balance": 0, "voucher_balance": 0, "cash_balance": -1},
            }
        )["amounts"]["cash_balance"]
        == "-1"
    )
    for payload in (
        {"code": 401, "status": False, "data": {"available_balance": 999}},
        {
            "code": 0,
            "status": True,
            "data": {"available_balance": True, "voucher_balance": 0, "cash_balance": 0},
        },
        {
            "code": 0,
            "status": True,
            "data": {"available_balance": 1, "voucher_balance": -1, "cash_balance": 2},
        },
    ):
        with pytest.raises(ValueError):
            parse_moonshot_prepaid_balance(payload)
