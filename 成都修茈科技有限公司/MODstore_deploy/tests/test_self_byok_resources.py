"""Own-account provider metadata: no credential decryption or cross-account rows."""
from types import SimpleNamespace

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from modstore_server import llm_api
from modstore_server.models import UserLlmCredential


def test_self_byok_resources_reads_provider_column_only(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    UserLlmCredential.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add_all([
            UserLlmCredential(user_id=1, provider="moonshot", api_key_encrypted="fixture-secret-a"),
            UserLlmCredential(user_id=2, provider="xiaomi", api_key_encrypted="fixture-secret-b"),
            UserLlmCredential(user_id=1, provider="openai", api_key_encrypted=""),
        ])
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
        assert result["providers"] == [{"provider": expected, "quota_status": "unknown", "quota_windows": []}]
        assert "fixture-secret" not in response.text
    assert len(observed) == 2
    assert all("provider" in select and "api_key_encrypted" not in select for select in observed)
    engine.dispose()
