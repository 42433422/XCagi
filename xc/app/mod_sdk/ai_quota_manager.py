"""Tenant-owned BYOK metadata projection for the signed AI Quota Manager Mod."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from fastapi import HTTPException, Request

MODULE_ID = "xcagi-ai-quota-manager"
_PROVIDER_ID = re.compile(r"[a-z][a-z0-9_-]{0,39}")


def authorize_installed(context: dict[str, Any], *, mods_root: str | None = None) -> tuple[int, int]:
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
    from app.infrastructure.mods.install_receipts import read_verified_install

    try:
        actor = _bound_actor(context, required_mod_ids=(MODULE_ID,))
        tenant = str(actor.tenant_id or "")
        if (
            not tenant or str(context.get("tenant_id") or "") != tenant
            or context["_actor_authorization"].get("mod_id") not in ("", MODULE_ID)
            or context["_actor_authorization"].get("tier") != "enterprise"
        ):
            raise PermissionError("只允许已经授权的企业自有模型账户")
        market = context["_actor_authorization"].get("market_authorization") or {}
        market_owner = market.get("account_owner_id")
        if (
            type(market_owner) is not int or market_owner <= 0
            or market.get("session_owner_id") != market_owner
            or market.get("account_kind") != "enterprise"
            or market.get("impersonating_owner_id") is not None
            or market.get("is_admin") is True
        ):
            raise PermissionError("当前账号尚未完成本人自有市场账号绑定")
        install = read_verified_install(MODULE_ID, mods_root=mods_root)
        if (
            not install or install.get("requires_restart")
            or install.get("runtime_status") not in ("running", "backend_loaded")
            or install.get("owner_scope") != f"tenant:{tenant}"
        ):
            raise PermissionError("当前企业未启用已验证的模块安装")
        return int(actor.id), market_owner
    except AgentModAuthorizationError as exc:
        raise PermissionError("当前登录未授权此模块") from exc


def project_customer_resources(raw: dict[str, Any]) -> dict[str, Any]:
    """Accept only the narrow self-BYOK response. No guessed provider balances."""
    if raw.get("success") is not True or raw.get("scope") != "customer_byok":
        return {"success": False, "scope": "customer_byok", "sampled_at": None, "providers": []}
    from app.application.quota_window_projection import xiaomi_credit_windows

    facts = raw.get("providers")
    providers = []
    seen = set()
    for item in facts if isinstance(facts, list) else []:
        if not isinstance(item, dict):
            continue
        provider = item.get("provider")
        if not isinstance(provider, str) or not _PROVIDER_ID.fullmatch(provider) or provider in seen:
            continue
        seen.add(provider)
        status, windows = "unknown", []
        if provider == "xiaomi" and isinstance(item.get("quota"), dict):
            status, windows = xiaomi_credit_windows(item["quota"], checked_at=item.get("quota_checked_at"))
        providers.append({
            "provider": provider,
            "sample_tokens": None,
            "quota_status": status,
            "quota_windows": windows,
            "estimated_work_seconds": None,
        })
    sampled_at = None
    if isinstance(raw.get("sampled_at"), str):
        try:
            parsed = datetime.fromisoformat(raw["sampled_at"])
            if parsed.tzinfo is not None:
                sampled_at = parsed.isoformat()
        except ValueError:
            pass
    return {
        "success": True, "scope": "customer_byok",
        "sampled_at": sampled_at,
        "providers": providers,
    }


async def customer_resource_request(request: Request) -> dict[str, Any]:
    from app.application.market_account import owned_byok_resource_status
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    try:
        context = request_runtime_context(request)
        owner = authorize_installed(context)
        result = await owned_byok_resource_status(
            request, owner_id=owner[0], market_owner_id=owner[1],
        )
        # The account and installation can change during the authorized read.
        if authorize_installed(request_runtime_context(request)) != owner:
            raise PermissionError("登录状态已变化")
        return project_customer_resources(result)
    except PermissionError as exc:
        raise HTTPException(403, "当前账号无权读取此模块") from exc
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(503, "自有模型资源暂不可用，请重新登录后重试") from exc
