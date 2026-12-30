"""Exercise signed super modules through actual host sessions and SQL approval."""

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.db.models.user import Session as LoginSession
from app.enterprise.mod_entitlements import request_entitlement_scope, set_session_entitlements
from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.package import ModPackage
from app.infrastructure.mods.registry import ModRegistry
from scripts.dev.publish_modstore import public_manifest_allowed
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def assert_signed_super_module_lifecycle(tmp_path, monkeypatch, trusted_actor, slug, tool, tenant):
    root = tmp_path / "mods"
    root.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    manager = mod_manager.ModManager(str(root))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    signing_key = Ed25519PrivateKey.generate()
    key_file = tmp_path / "test-signing-key.pem"
    key_file.write_bytes(
        signing_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setattr(
        "app.infrastructure.mods.trusted_keys.load_trusted_public_keys",
        lambda: [signing_key.public_key()],
    )

    mid = "xcagi-super-" + slug
    owner = trusted_actor(tenant_id=tenant, role="admin", tier="admin", mod_id=mid)
    with owner.factory.begin() as db:
        row = db.get(LoginSession, owner.session_row_id)
        row.market_user_id = 73
        row.tenant_id = tenant
        row.account_kind, row.market_is_admin = "admin", True
    repo = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository._agent_run_repository", repo
    )
    host = FastAPI()
    from fastapi import Request

    from app.mod_sdk.super_employee_market import require_super_install, visible_super_employee_ids
    from app.security.mobile_jwt import _issue_token

    monkeypatch.delenv("XCAGI_SUPER_EMPLOYEE_MARKET_ONLY", raising=False)
    token = _issue_token(
        user_id=owner.user_id, session_id=owner.session_id, account_kind="admin",
        username="synthetic-admin", ttl_hours=1, token_type="access",
    )
    mobile_request = Request({
        "type": "http", "method": "GET", "path": "/api/mobile/v1/contacts/fixed",
        "headers": [(b"authorization", f"Bearer {token}".encode()),
                    (b"x-session-id", b"untrusted-conflicting-session")],
    })
    assert visible_super_employee_ids(owner.request) == set()
    assert visible_super_employee_ids(mobile_request) == set()
    source = Path(__file__).resolve().parents[1] / "mods" / "tools" / mid
    assert public_manifest_allowed(json.loads((source / "manifest.json").read_text()))
    with request_entitlement_scope():
        set_session_entitlements(
            market_user_id=73, market_username="test", entitled_client_mod_ids={mid}
        )
        package = ModPackage(str(source)).create_package(
            str(tmp_path / "packages"), include_signature=True, private_key=str(key_file)
        )
        ok, detail, _ = manager.install_mod_package(
            package, owner_scope="tenant:71" if tenant else f"session:{owner.user_id}"
        )
        assert ok, detail
        assert mod_manager._register_single_mod_http_routes(host, manager, mid)
    assert visible_super_employee_ids(owner.request) == {f"{slug}-super-employee"}
    assert visible_super_employee_ids(mobile_request) == {f"{slug}-super-employee"}
    require_super_install(mobile_request, slug)
    client = TestClient(host, headers=owner.headers)
    path = f"/api/mod/{mid}/messages"
    task = {"message": "test", "request_id": "unique"}
    assert client.post(path, json=dict(task, tool="other")).status_code == 422
    assert (
        client.get(path, headers={"X-XCAGI-Active-Mod-Id": "xcagi-super-other"}).status_code == 403
    )
    response = client.get(path)
    assert response.status_code == 200, response.text
    response = client.post(path, json=task)
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["execution_state"] == "waiting_approval", receipt
    assert repo.get(receipt["run_id"]).steps[0].params["tool"] == tool
    assert client.post(path, json=task).json()["run_id"] == receipt["run_id"]
    from app.fastapi_routes.domains.agent import agent_routes

    queue = agent_routes.SQLAlchemyTaskExecutionRepository(session_factory=owner.factory)
    monkeypatch.setattr(agent_routes, "get_task_execution_repository", lambda: queue)
    monkeypatch.setattr(agent_routes, "notify_agent_task_dispatcher", lambda: None)
    url = f"/api/mod/{mid}/runs/{receipt['run_id']}"
    status = client.get(url)
    assert status.status_code == 200, status.text
    grant = status.json()["approval"]["grant"]
    assert client.post(url + "/approve", json={"approval_grant": "bad"}).status_code == 403
    accepted = client.post(url + "/approve", json={"approval_grant": grant})
    assert accepted.status_code == 202, accepted.text
    assert queue.get(receipt["run_id"])
    with owner.factory.begin() as db:
        db.get(LoginSession, owner.session_row_id).entitled_mod_ids_json = "[]"
    assert client.get(path).status_code == 403
    assert client.post(path, json=task).status_code == 403
    assert visible_super_employee_ids(owner.request) == set()
    assert visible_super_employee_ids(mobile_request) == set()
    # Regrant only this test owner's original entitlement; actual uninstall then
    # removes availability without removing the already persisted task receipt.
    with owner.factory.begin() as db:
        db.get(LoginSession, owner.session_row_id).entitled_mod_ids_json = json.dumps([mid])
    assert visible_super_employee_ids(owner.request) == {f"{slug}-super-employee"}
    removed, detail = manager.uninstall_mod(mid)
    assert removed, detail
    assert visible_super_employee_ids(owner.request) == set()
    assert repo.get(receipt["run_id"]) is not None


@pytest.mark.parametrize("tenant", [71, None])
@pytest.mark.parametrize(
    ("slug", "tool"),
    [("codex", "codex"), ("cursor", "cursor_agent"), ("trae", "trae"), ("claude", "claude_code")],
)
def test_signed_super_module(tmp_path, monkeypatch, trusted_actor, slug, tool, tenant):
    assert_signed_super_module_lifecycle(tmp_path, monkeypatch, trusted_actor, slug, tool, tenant)
