"""Host SQL grant primitive for reviewed MCP read-only presets.

Each grant binds one preset (a built-in managed preset or a named server from local
operator MCP config) to one owner identity and reviewed read-only action names.
This is a narrow persistence contract, not a connection manager. The caller must
first obtain an owner identity from the live authenticated management session.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.db.models.ai import UserPreference
from app.db.models.ai_employee import AiEmployeeProfile

PRESET = "x-docs"
TOOL_ID = "mcp__aio_input_x_docs"
TOOLS = frozenset({"search_x", "query_docs_filesystem_x"})
SERVER_SERVICE_PREFIX = "mcp-server:"
RESERVED_SERVER_PREFIX = "aio-input-"


@dataclass(frozen=True)
class InputOwner:
    local_user_id: int
    market_owner_id: int
    tenant_id: int | None

    def storage_owner(self) -> str:
        if (type(self.local_user_id) is not int or self.local_user_id <= 0
                or type(self.market_owner_id) is not int or self.market_owner_id <= 0
                or (self.tenant_id is not None
                    and (type(self.tenant_id) is not int or self.tenant_id <= 0))):
            raise ValueError("invalid MCP input owner")
        return f"identity:mcp-input:{self.local_user_id}:{self.market_owner_id}:{self.tenant_id or 0}"


@dataclass(frozen=True)
class InputGrant:
    revision: int = 0
    active: bool = False
    employee_id: str = ""


class InputGrantConflict(ValueError):
    """CAS mismatch; reload and ask the same owner to approve the current proposal."""


def server_service_id(server_name: str) -> str:
    """Canonical service_id / grant preference key for one operator-configured server."""
    return f"{SERVER_SERVICE_PREFIX}{server_name}"


def is_reserved_server_name(server_name: str) -> bool:
    """Operator config entries cannot claim built-in managed server identities."""
    from app.application.tools.mcp.registry import tool_id_for

    name = str(server_name or "")
    return name.startswith(RESERVED_SERVER_PREFIX) or tool_id_for(name) == TOOL_ID


def operator_service_allowed(server_name: str) -> bool:
    """Whether a non-reserved operator server maps to a schema-valid service_id."""
    name = str(server_name or "")
    return bool(
        name and name == name.strip() and len(server_service_id(name)) <= 128
        and not is_reserved_server_name(name)
    )


def _operator_preset_entry(
    *, tool_id: str | None = None, service_id: str | None = None,
) -> tuple[str, str, frozenset[str]] | None:
    from app.application.tools.mcp.registry import tool_id_for
    from app.infrastructure.mcp.config import load_server_configs

    for config in load_server_configs():
        if not operator_service_allowed(config.name):
            continue
        resolved_tool = tool_id_for(config.name)
        if tool_id is not None and resolved_tool != tool_id:
            continue
        service = server_service_id(config.name)
        if service_id is not None and service != service_id:
            continue
        actions = frozenset(
            name for name in config.read_only_tools
            if config.allowed_tools is None or name in config.allowed_tools
        )
        return service, resolved_tool, actions
    return None


def allowed_actions_for(tool_id: str, preset: str = PRESET) -> frozenset[str]:
    """Reviewed read-only action names currently permitted by this preset's config."""
    if preset == PRESET:
        return TOOLS if tool_id == TOOL_ID else frozenset()
    entry = _operator_preset_entry(tool_id=tool_id, service_id=preset)
    return entry[2] if entry is not None else frozenset()


def _grant_row(db, owner: InputOwner, preset: str = PRESET):
    return db.scalar(select(UserPreference).where(
        UserPreference.user_id == owner.storage_owner(),
        UserPreference.preference_key == preset,
    ))


def _parse(value: str | None) -> InputGrant:
    data = json.loads(value) if isinstance(value, str) else None
    if (
        not isinstance(data, dict) or set(data) != {"revision", "active", "employee_id"}
        or type(data["revision"]) is not int or data["revision"] <= 0
        or type(data["active"]) is not bool
        or not isinstance(data["employee_id"], str) or len(data["employee_id"]) > 128
        or data["employee_id"] != data["employee_id"].strip()
    ):
        raise ValueError("invalid stored MCP input grant")
    return InputGrant(**data)


def _owns_employee(db, owner: InputOwner, employee_id: str) -> bool:
    if not employee_id:
        return True  # Owner's own conversation only, not an arbitrary employee.
    return db.scalar(select(AiEmployeeProfile.id).where(
        AiEmployeeProfile.employee_id == employee_id,
        AiEmployeeProfile.owner_user_id == owner.local_user_id,
    )) is not None


def read_grant(db, owner: InputOwner, preset: str = PRESET) -> InputGrant:
    row = _grant_row(db, owner, preset)
    return _parse(row.preference_value) if row is not None else InputGrant()


def write_grant(
    db, owner: InputOwner, *, expected_revision: int, active: bool, employee_id: str,
    preset: str = PRESET,
) -> InputGrant:
    """Persist a CAS decision; caller remains responsible for transaction commit."""
    if (
        type(expected_revision) is not int or expected_revision < 0
        or type(active) is not bool or not isinstance(employee_id, str)
        or employee_id != employee_id.strip() or len(employee_id) > 128
        or not isinstance(preset, str) or not preset or preset != preset.strip()
        or len(preset) > 200
        or (active and not _owns_employee(db, owner, employee_id))
    ):
        raise ValueError("invalid MCP input authorization")
    row = _grant_row(db, owner, preset)
    prior = _parse(row.preference_value) if row is not None else InputGrant()
    if prior.revision != expected_revision:
        raise InputGrantConflict("MCP input authorization changed")
    next_grant = InputGrant(prior.revision + 1, active, employee_id if active else "")
    value = json.dumps(asdict(next_grant), sort_keys=True)
    if row is None:
        try:
            with db.begin_nested():
                db.add(UserPreference(user_id=owner.storage_owner(), preference_key=preset,
                                      preference_value=value))
                db.flush()
        except IntegrityError:
            raise InputGrantConflict("MCP input authorization changed") from None
    else:
        changed = db.execute(update(UserPreference).where(
            UserPreference.id == row.id,
            UserPreference.preference_value == row.preference_value,
        ).values(preference_value=value)).rowcount
        if changed != 1:
            raise InputGrantConflict("MCP input authorization changed")
    return next_grant


def stored_input_allowed(
    db, owner: InputOwner, *, employee_id: str, tool_id: str, action: str,
    preset: str = PRESET,
) -> bool:
    """Only a live active entitlement matches the same principal/employee/exact action."""
    if action not in allowed_actions_for(tool_id, preset):
        return False
    try:
        binding = read_grant(db, owner, preset=preset)
        return binding.active and binding.employee_id == employee_id and _owns_employee(db, owner, employee_id)
    except (ValueError, TypeError):
        return False


def live_input_owner(context: dict) -> InputOwner | None:
    """Use the live platform or desktop local-admin identity, never request inputs."""
    from app.application.desktop_admin_gate import is_desktop_runtime, local_admin_request
    from app.application.tools.platform_read import platform_read_allowed
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        _bound_actor,
        verified_market_admin,
    )
    from app.node_role import company_platform_host, passive_node_enabled
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    if (
        passive_node_enabled() or not isinstance(context, dict)
        or "_credential_authorization" in context
    ):
        return None
    desktop = not company_platform_host()
    if desktop and not is_desktop_runtime():
        return None
    try:
        actor = _bound_actor(context)
        binding = context.get("_actor_authorization")
        if not isinstance(binding, dict):
            return None
        if desktop:
            # 小X desktop admin runs on the same host as its local session; only the
            # host-issued local-admin request and a sealed non-impersonating admin qualify.
            if not (
                (local_admin_request.get() or context.get("_local_admin_request") is True)
                and verified_market_admin(binding)
                and str(binding.get("tier") or "") == "admin"
                and not binding.get("mod_id")
                and str(context.get("user_id") or "") == str(actor.id)
            ):
                return None
        elif not platform_read_allowed(context, resolved_actor=actor):
            return None
        market = binding["market_authorization"]
        tenant = binding["execution_tenant_id"]
        if tenant != binding["tenant_id"]:
            return None
        if desktop and str(context.get("tenant_id") or "") != str(tenant or ""):
            return None
        owner = InputOwner(actor.id, market["session_owner_id"], int(tenant) if tenant else None)
        owner.storage_owner()
        return owner
    except (AgentModAuthorizationError, ValueError, TypeError, KeyError, *RECOVERABLE_ERRORS):
        return None


def employee_declares_input(
    employee_id: str, tool_id: str = TOOL_ID, actions: frozenset[str] | None = None,
) -> bool:
    """Require the existing employee pack's explicit approved capability declaration."""
    from app.application.agent_orchestrator.tool_permission import employee_tool_denial
    from app.application.employee_runtime.loader import (
        load_employee_pack_from_disk,
        parse_employee_config_v2,
    )
    from app.application.employee_runtime.tool_scope import _explicit_allowlist
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    required = TOOLS if actions is None else actions
    if not required:
        return False
    try:
        pack = load_employee_pack_from_disk(employee_id)
        manifest = pack["manifest"]
        allowed = _explicit_allowlist(parse_employee_config_v2(manifest), manifest)
        return bool(allowed) and all(
            not employee_tool_denial(allowed, tool_id, action) for action in required
        )
    except (ValueError, TypeError, KeyError, *RECOVERABLE_ERRORS):
        return False


def live_input_allowed(context: dict, tool_id: str, action: str) -> bool:
    """Shared discovery/dispatch gate; re-read the original SQL grant on every check."""
    if tool_id == TOOL_ID:
        preset, actions = PRESET, TOOLS
    else:
        entry = _operator_preset_entry(tool_id=tool_id)
        if entry is None:
            return False
        preset, _, actions = entry
    if action not in actions:
        return False
    owner = live_input_owner(context)
    if owner is None:
        return False
    employee = context.get("employee_id") or ""
    if not isinstance(employee, str):
        return False
    if employee:
        # The employee's own existing approved tool list must still grant it.
        from app.application.agent_orchestrator.tool_permission import employee_tool_denial

        if "employee_tool_allowlist" not in context or employee_tool_denial(
            context["employee_tool_allowlist"], tool_id, action
        ):
            return False
        if not employee_declares_input(employee, tool_id, actions):
            return False
    from app.db import HostSessionLocal
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    try:
        with HostSessionLocal() as db:
            return stored_input_allowed(
                db, owner, employee_id=employee, tool_id=tool_id, action=action, preset=preset,
            )
    except RECOVERABLE_ERRORS:
        return False


def any_active_input_grant(preset: str = PRESET) -> bool:
    """Global public schema metadata may be discovered only after an explicit owner decision.

    No account metadata, credentials or authority enter the shared catalog.
    """
    from app.application.desktop_admin_gate import is_desktop_runtime
    from app.db import HostSessionLocal
    from app.node_role import company_platform_host, passive_node_enabled
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    if passive_node_enabled() or (
        not company_platform_host() and not is_desktop_runtime()
    ):
        return False
    try:
        with HostSessionLocal() as db:
            values = db.scalars(select(UserPreference.preference_value).where(
                UserPreference.user_id.startswith("identity:mcp-input:"),
                UserPreference.preference_key == preset,
            ))
            for value in values:
                try:
                    if _parse(value).active:
                        return True
                except (ValueError, TypeError):
                    continue
    except RECOVERABLE_ERRORS:
        return False
    return False


def managed_config(preset: str = PRESET):
    """Fixed public preset endpoint only; operator servers already load from operator config."""
    from app.infrastructure.mcp.config import _server_config, x_docs_input_proposal

    if preset != PRESET:
        return None
    return _server_config("aio-input-x-docs", x_docs_input_proposal()["config"])
