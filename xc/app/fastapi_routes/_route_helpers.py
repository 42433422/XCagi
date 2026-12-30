"""Shared helpers for FastAPI route registration."""

from __future__ import annotations

import importlib
import logging
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from app.domain.shared_services import service_failure, service_success
from app.http.error_codes import error_envelope
from app.runtime_integrity import record_runtime_component

logger = logging.getLogger(__name__)


route_success = service_success


def route_failure(status_code: int, /, **fields: Any) -> JSONResponse:
    """Preserve each route's error fields and their order in the wire response."""
    return JSONResponse(service_failure(**fields), status_code=status_code)


def route_error(
    status: int, code: str, message: str, *, details: dict[str, Any] | None = None
) -> JSONResponse:
    """Keep the nested error contract separate from flat service failures."""
    return JSONResponse(error_envelope(code, message, details=details), status_code=status)


def require_execution_host(request: Request) -> None:
    """Reject core actions on peers and with credentials issued for cloud relay only."""
    from app.node_role import company_platform_host, passive_node_enabled
    from app.security.mobile_jwt import mobile_bearer_requires_desktop

    if passive_node_enabled() or mobile_bearer_requires_desktop(
        request.headers.get("authorization", "")
    ):
        raise HTTPException(status_code=503, detail="desktop_host_required")
    if company_platform_host():
        from app.infrastructure.auth.agent_mod_scope import company_control_session
        from app.infrastructure.auth.agent_principal import require_agent_principal

        principal = require_agent_principal(request, x_user_id=None)
        if not company_control_session(principal.actor_authorization):
            raise HTTPException(status_code=503, detail="desktop_host_required")


def is_ci_strict() -> bool:
    """When CI=1, optional route import failures should fail the build."""
    return os.environ.get("CI", "").strip().lower() in ("1", "true", "yes", "on")


def import_and_mount(app: FastAPI, module_path: str, router_attr: str, prefix: str) -> None:
    """Record the mount result without changing the caller's exception strategy."""
    ok = False
    try:
        module = importlib.import_module(module_path)
        router = getattr(module, router_attr)
        if prefix:
            app.include_router(router, prefix=prefix)
        else:
            app.include_router(router)
        ok = True
    finally:
        record_runtime_component(
            app,
            f"route:{module_path}:{router_attr}:{prefix}",
            ok=ok,
            detail="" if ok else "Route registration failed",
        )
