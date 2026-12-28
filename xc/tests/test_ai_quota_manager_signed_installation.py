"""Signed quota Mod integration with synthetic accounts only; never calls model vendors."""
import asyncio
import json
from datetime import UTC
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.tools.mod_tool_registry import (
    discover_mod_tool_declarations,
    execute_mod_action,
)
from app.db.models.user import Session as LoginSession
from app.enterprise.mod_entitlements import request_entitlement_scope, set_session_entitlements
from app.fastapi_routes.domains.agent.route_support import request_runtime_context
from app.fastapi_routes.mods_routes import get_mods_router
from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.install_receipts import read_verified_install
from app.infrastructure.mods.package import ModPackage
from app.infrastructure.mods.registry import ModRegistry
from app.mod_sdk.ai_quota_manager import MODULE_ID, project_customer_resources
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_projection_rejects_admin_scope_and_removes_unverified_provider_fields():
    assert project_customer_resources({"success": True, "scope": "platform_admin", "providers": []})["success"] is False
    data = project_customer_resources({
        "scope": "customer_byok", "success": True, "sampled_at": "2026-12-29T00:00:00Z",
        "providers": [{"provider": "moonshot", "masked_key": "fixture-secret",
                       "quota_windows": [{"remaining": 999}], "platform_balance": 10}],
        "wallet": {"balance": 100},
    })
    assert data["providers"][0]["quota_windows"] == []
    assert data["providers"][0]["sample_tokens"] is None
    assert "fixture-secret" not in json.dumps(data)
    assert "wallet" not in data


def test_signed_quota_mod_rechecks_current_user_entitlement_and_uninstall(tmp_path, monkeypatch, trusted_actor):
    root = tmp_path / "mods"
    root.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    manager = mod_manager.ModManager(str(root))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    key = Ed25519PrivateKey.generate()
    key_file = tmp_path / "test-signing-key.pem"
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    monkeypatch.setattr("app.infrastructure.mods.trusted_keys.load_trusted_public_keys", lambda: [key.public_key()])

    owner = trusted_actor(tenant_id=71, mod_id=MODULE_ID)
    peer = trusted_actor(tenant_id=71, mod_id=MODULE_ID)
    outsider = trusted_actor(tenant_id=72, mod_id=MODULE_ID)
    def grant(actor, products):
        with actor.factory.begin() as db:
            row = db.get(LoginSession, actor.session_row_id)
            # Model a completed market-login synchronization, not a partly initialized session.
            row.market_user_id = actor.user_id
            row.market_is_enterprise = True
            row.account_kind = "enterprise"
            row.tenant_id = actor.tenant_id
            row.user.market_user_id = actor.user_id
            row.entitled_mod_ids_json = json.dumps(products)
    for actor in (owner, peer, outsider):
        grant(actor, [MODULE_ID])
    read_calls = []
    async def read_self(_request, *, owner_id, market_owner_id):
        assert owner_id == market_owner_id
        read_calls.append(owner_id)
        provider = {owner.user_id: "moonshot", peer.user_id: "xiaomi"}[owner_id]
        return {"success": True, "scope": "customer_byok", "account_owner_id": market_owner_id,
                "sampled_at": "2026-12-29T00:00:00Z", "providers": [{"provider": provider, "masked_key": "fixture-secret"}]}
    monkeypatch.setattr("app.application.market_account.owned_byok_resource_status", read_self)
    host = FastAPI()
    host.include_router(get_mods_router())
    client = TestClient(host)
    mod = Path(__file__).resolve().parents[1] / "mods" / "tools" / MODULE_ID
    assert "/api/xcmax/admin/model-resources" not in (mod/"frontend/runtime/index.js").read_text()
    with request_entitlement_scope():
        set_session_entitlements(market_user_id=owner.user_id, market_username="fixture", entitled_client_mod_ids={MODULE_ID})
        package = ModPackage(str(mod)).create_package(str(tmp_path / "packages"), include_signature=True, private_key=str(key_file))
        ok, detail, _ = manager.install_mod_package(package, owner_scope="tenant:71")
        assert ok, detail
        assert read_verified_install(MODULE_ID, mods_root=str(root))["owner_scope"] == "tenant:71"
        assert mod_manager._register_single_mod_http_routes(host, manager, MODULE_ID)

    tool_id = "mod__" + MODULE_ID
    visible = discover_mod_tool_declarations(MODULE_ID)
    assert visible[tool_id]["actions"]["query_status"]["read_only"] is True
    async def call_tool(parameters=None):
        return await execute_mod_action(tool_id, "query_status", parameters or {}, request_runtime_context(owner.request))
    tool_result = asyncio.run(call_tool())
    assert not asyncio.run(call_tool({"user_id": peer.user_id}))["success"]
    assert tool_result["success"], tool_result
    endpoint = f"/api/mod/{MODULE_ID}/status"
    for actor, provider in ((owner, "moonshot"), (peer, "xiaomi")):
        response = client.get(endpoint, headers=actor.headers)
        assert response.status_code == 200, response.text
        assert response.json()["providers"][0]["provider"] == provider
        assert response.json()["providers"][0]["quota_windows"] == []
        assert "fixture-secret" not in response.text
        assert response.headers["cache-control"] == "no-store"
    assert read_calls == [owner.user_id, owner.user_id, peer.user_id]
    assert client.get(endpoint, headers=outsider.headers).status_code == 403
    grant(owner, [])
    assert client.get(endpoint, headers=owner.headers).status_code == 403
    assert read_calls == [owner.user_id, owner.user_id, peer.user_id]
    grant(owner, [MODULE_ID])
    assert client.get(endpoint, headers=owner.headers).status_code == 200
    ok, detail = manager.uninstall_mod(MODULE_ID)
    assert ok, detail
    assert client.get(endpoint, headers=owner.headers).status_code in (403, 404)
    assert tool_id not in discover_mod_tool_declarations(MODULE_ID)
    assert not asyncio.run(call_tool())["success"]
    assert read_calls == [owner.user_id, owner.user_id, peer.user_id, owner.user_id]


@pytest.mark.asyncio
async def test_desktop_own_provider_bridge_never_falls_back_to_request_token(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from app.application import market_account

    resolve = AsyncMock(return_value="fixture-bound-session-token")
    own_session = Mock(return_value="fixture-session")
    old_fallback = Mock(side_effect=AssertionError("caller authorization fallback is forbidden"))
    identity = SimpleNamespace(
        current_owner=lambda _request: 1, owned_session=own_session,
        resolve_token=resolve, auth_header=lambda token: f"Bearer {token}",
        fallback_auth=old_fallback,
    )
    proxy = AsyncMock(return_value={"success": True, "scope": "customer_byok", "account_owner_id": 101, "providers": []})
    monkeypatch.setattr(market_account, "_request_identity", lambda: identity)
    monkeypatch.setattr(market_account, "_proxy_json", proxy)
    request = SimpleNamespace(headers={"Authorization": "Bearer fixture-other-user-token"})
    with pytest.raises(PermissionError):
        await market_account.owned_byok_resource_status(request, owner_id=2, market_owner_id=101)
    proxy.assert_not_called()
    own_session.return_value = None
    with pytest.raises(PermissionError):
        await market_account.owned_byok_resource_status(request, owner_id=1, market_owner_id=101)
    proxy.assert_not_called()
    own_session.return_value = "fixture-session"
    await market_account.owned_byok_resource_status(request, owner_id=1, market_owner_id=101)
    proxy.assert_awaited_once_with("GET", "/api/llm/self/byok-resources?include_quota=true",
        authorization="Bearer fixture-bound-session-token", return_error_payload=True)
    old_fallback.assert_not_called()
    proxy.return_value = {"success": True, "scope": "customer_byok", "account_owner_id": 102, "providers": []}
    with pytest.raises(PermissionError):
        await market_account.owned_byok_resource_status(request, owner_id=1, market_owner_id=101)


def test_customer_only_projects_current_exact_mimo_monitor_facts():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(UTC)
    data = project_customer_resources({
        "success": True, "scope": "customer_byok", "providers": [{
            "provider": "xiaomi", "quota_checked_at": now.isoformat(),
            "quota": {"source": "xiaomi_token_plan_api", "visibility": "exact", "remaining_percent": 40,
                "resources": [{"resource": "general", "total_credits": 100, "used_credits": 60,
                               "interval_reset_at_ms": int((now + timedelta(hours=1)).timestamp() * 1000)}]},
        }],
    })
    assert data["providers"][0]["quota_windows"][0]["remaining"] == 40
