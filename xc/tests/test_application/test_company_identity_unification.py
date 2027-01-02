"""Unified company identity bound once at login and shared by HTTP, background and child employees."""

from __future__ import annotations

import copy

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _bind_tenant_actor(
    trusted_actor, *, tenant_id, company_name, role="user", tier="enterprise", permissions=None
):
    from app.application.agent_orchestrator.runtime_context import authenticated_runtime_context
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope
    from app.infrastructure.auth.agent_principal import require_agent_principal

    actor = trusted_actor(tenant_id=tenant_id, role=role, tier=tier, permissions=permissions)
    with actor.factory.begin() as db:
        if tenant_id is not None:
            tenant = db.get(Tenant, tenant_id)
            if tenant is None:
                tenant = Tenant(
                    id=tenant_id, code=f"c{tenant_id}", name=company_name, is_active=True
                )
                db.add(tenant)
            else:
                tenant.name = company_name
        row = db.get(UserSession, actor.session_row_id)
        row.tenant_id = tenant_id
        row.account_kind = tier
        row.company_brand = company_name
        row.market_is_enterprise = tier == "enterprise"
        user = db.get(User, actor.user_id)
        user.tenant_id = tenant_id
    binding = bind_agent_actor_scope(session_id=actor.session_id, user_id=str(actor.user_id))
    principal = require_agent_principal(actor.request, x_user_id=None)
    http_ctx = authenticated_runtime_context({}, principal)
    assert http_ctx["_actor_authorization"] == binding
    return actor, http_ctx


@pytest.mark.asyncio
async def test_login_finalize_returns_company_identity_matching_runtime_permissions(
    trusted_actor, monkeypatch
):
    from app.application.enterprise_login_finalize import finalize_enterprise_login
    from app.application.tenant_rbac_policy import login_permissions
    from app.db.models.user import User

    actor, _ctx = _bind_tenant_actor(
        trusted_actor,
        tenant_id=101,
        company_name="甲制造公司",
        permissions=["customer.view"],
    )
    result = {
        "success": True,
        "user": {"id": actor.user_id},
        "company_brand": "甲制造公司",
    }
    monkeypatch.setattr(
        "app.application.desktop_admin_gate.reject_admin_on_desktop", lambda **kwargs: None
    )
    out = await finalize_enterprise_login(
        result=result,
        session_id=actor.session_id,
        market_result=None,
        account_kind="enterprise",
        username=f"actor-{actor.session_id[:8]}",
        sku="enterprise",
        skip_market_sync=True,
    )
    assert out.get("success") is True
    identity = out.get("company_identity")
    assert isinstance(identity, dict), "登录结果缺少统一公司身份 company_identity"
    assert identity["company_id"] == "101"
    assert identity["company_name"] == "甲制造公司"
    assert identity["scope_kind"] == "company"
    assert identity["data_scope"]["scope"] == "company"
    assert str(identity["data_scope"]["tenant_id"]) == "101"
    with actor.factory() as db:
        user = db.get(User, actor.user_id)
        expected_perms = login_permissions(db, user)
    assert sorted(out["permissions"]) == sorted(expected_perms)


def test_http_background_and_subemployee_share_exact_company_identity(trusted_actor):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.runtime_context import (
        merge_runtime_context,
        validate_conversation_context,
    )
    from app.application.agent_orchestrator.tool_permission import handoff_runtime_context
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    _actor, http_ctx = _bind_tenant_actor(
        trusted_actor, tenant_id=201, company_name="甲制造公司", permissions=["customer.view"]
    )
    run = AgentRun(user_id=str(http_ctx["user_id"]), message="bg")
    run.metadata["runtime_context"] = copy.deepcopy(http_ctx)
    bg_ctx = merge_runtime_context(run, {})

    parent_with_int_tenant = {**http_ctx, "tenant_id": 201, "_local_admin_request": True}
    child_ctx = handoff_runtime_context(
        parent_with_int_tenant,
        employee_id="emp-1",
        allowlist=["customer.view"],
        parent_task_id="task-parent",
        parent_run_id="run-parent",
    )

    identity = http_ctx["_actor_authorization"].get("company_identity")
    assert isinstance(identity, dict) and identity.get("company_name") == "甲制造公司"
    assert bg_ctx["_actor_authorization"]["company_identity"] == identity
    assert child_ctx["_actor_authorization"]["company_identity"] == identity
    assert (
        child_ctx["tenant_id"] == child_ctx["_actor_authorization"]["execution_tenant_id"] == "201"
    )
    assert child_ctx["user_id"] == child_ctx["_actor_authorization"]["user_id"]
    assert child_ctx.get("_local_admin_request") is True

    _bound_actor(http_ctx)
    _bound_actor(bg_ctx)
    _bound_actor(child_ctx)


def test_assistant_identity_states_bound_company_across_surfaces(trusted_actor):
    from app.application.agent_orchestrator.tool_permission import handoff_runtime_context
    from app.application.agent_runtime.chat import assistant_identity

    _a, ctx_a = _bind_tenant_actor(
        trusted_actor, tenant_id=301, company_name="甲制造公司", permissions=["customer.view"]
    )
    _b, ctx_b = _bind_tenant_actor(
        trusted_actor, tenant_id=302, company_name="乙贸易公司", permissions=["customer.view"]
    )
    child_a = handoff_runtime_context(
        ctx_a,
        employee_id="emp-a",
        allowlist=["customer.view"],
        parent_task_id="t",
        parent_run_id="r",
    )
    id_a = assistant_identity(ctx_a)
    assert "甲制造公司" in id_a and "301" in id_a
    assert assistant_identity(child_a) == id_a

    id_b = assistant_identity(ctx_b)
    assert "乙贸易公司" in id_b
    assert "甲制造公司" not in id_b
    assert "乙贸易公司" not in id_a

    from app.application.ai_chat.compat.direct_reply import _messages
    from app.application.ai_chat.compat.models import XcagiCompatChatBody

    body = XcagiCompatChatBody(message="我们是谁", mode="online", context={})
    prompt_a = _messages(body, ctx_a, False)[0]["content"]
    assert "甲制造公司" in prompt_a and "乙贸易公司" not in prompt_a


def test_company_or_role_revocation_invalidates_bound_identity_for_parent_and_child(
    trusted_actor,
):
    from app.application.agent_orchestrator.tool_permission import handoff_runtime_context
    from app.application.tenant_rbac_policy import login_permissions
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        _bound_actor,
    )

    actor, ctx = _bind_tenant_actor(
        trusted_actor,
        tenant_id=401,
        company_name="权限测试公司",
        role="role-perm-revoke",
        permissions=["customer.view"],
    )
    child_ctx = handoff_runtime_context(
        ctx,
        employee_id="emp-revoke",
        allowlist=["customer.view"],
        parent_task_id="t",
        parent_run_id="r",
    )
    _bound_actor(ctx)
    _bound_actor(child_ctx)

    with actor.factory.begin() as db:
        user = db.get(User, actor.user_id)
        user.tenant_id = 402
        row = db.get(UserSession, actor.session_row_id)
        row.tenant_id = 402

    with pytest.raises(AgentModAuthorizationError):
        _bound_actor(ctx)
    with pytest.raises(AgentModAuthorizationError):
        _bound_actor(child_ctx)

    with actor.factory() as db:
        user = db.get(User, actor.user_id)
        assert user.role == "role-perm-revoke"
        assert "customer.view" in login_permissions(db, user)


def test_cross_company_context_rejected_and_legacy_binding_still_verifies(trusted_actor):
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        _actor_proof,
        _bound_actor,
    )

    _actor, ctx = _bind_tenant_actor(
        trusted_actor, tenant_id=501, company_name="甲公司", permissions=["customer.view"]
    )
    other_ctx = {**ctx, "tenant_id": "502"}
    with pytest.raises(AgentModAuthorizationError):
        _bound_actor(other_ctx)

    legacy_binding = {
        k: v
        for k, v in ctx["_actor_authorization"].items()
        if k not in ("company_identity", "proof")
    }
    legacy_binding["proof"] = _actor_proof(legacy_binding)
    legacy_ctx = {**ctx, "_actor_authorization": legacy_binding}
    assert _bound_actor(legacy_ctx).tenant_id == 501


def test_tutorial_execution_scope_keeps_real_company_identity(trusted_actor):
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope

    actor, _ctx = _bind_tenant_actor(
        trusted_actor,
        tenant_id=601,
        company_name="真实公司甲",
        permissions=["customer.view"],
    )
    shadow_tenant_id = 602
    from app.db.models.tenant import Tenant

    with actor.factory.begin() as db:
        db.add(Tenant(id=shadow_tenant_id, code="tutorial", name="教学沙箱", is_active=True))

    binding = bind_agent_actor_scope(
        session_id=actor.session_id,
        user_id=str(actor.user_id),
        execution_tenant_id=str(shadow_tenant_id),
    )
    identity = binding["company_identity"]
    assert identity["company_id"] == "601"
    assert identity["company_name"] == "真实公司甲"
    assert identity["data_scope"]["tenant_id"] == shadow_tenant_id
    assert "教学沙箱" not in identity["company_name"]


def test_platform_admin_identity_uses_platform_scope(trusted_actor):
    actor, ctx = _bind_tenant_actor(
        trusted_actor,
        tenant_id=None,
        company_name="平台管理员",
        role="admin",
        tier="admin",
        permissions=["customer.view"],
    )
    identity = ctx["_actor_authorization"].get("company_identity")
    assert isinstance(identity, dict)
    assert identity["scope_kind"] == "platform"
    assert identity["data_scope"]["scope"] == "platform"
    assert identity["data_scope"]["tenant_id"] is None
