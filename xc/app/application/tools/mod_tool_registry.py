"""Project signed, mounted Mod contracts through the existing workflow tool registry."""

from __future__ import annotations

import re
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.dependencies.utils import get_flat_params
from pydantic import TypeAdapter

from app.http.route_inventory import iter_effective_routes

_worker_app = ContextVar("mod_worker_app", default=None)


def _contract(meta):
    tool = (meta.ai_tools or {}).get("mod__" + meta.id)
    return tool if isinstance(tool, dict) else {}


def _actions(meta):
    from collections import Counter

    tool = _contract(meta)
    actions = tool.get("actions")
    if not isinstance(actions, dict):
        return {}
    valid = {}
    for name, spec in actions.items():
        if not isinstance(spec, dict) or not isinstance(name, str):
            continue
        method, path = spec.get("method"), spec.get("path")
        if not isinstance(spec.get("identity", {}), dict) or not isinstance(
            spec.get("collection", ""), str
        ):
            continue
        if not isinstance(path, str) or not re.fullmatch(
            r"[a-z0-9_-]+(?:/(?:[a-z0-9_-]+|\{[a-z_]+(?::int)?\}))*", path
        ):
            continue
        if method == "GET":
            if (
                spec.get("risk") != "low"
                or spec.get("read_only") is not True
                or not re.fullmatch(r"query_[a-z0-9_]+", name)
            ):
                continue
        elif (
            method not in ("POST", "PUT", "PATCH", "DELETE")
            or spec.get("risk") != "high"
            or spec.get("read_only") is not False
            or not re.fullmatch(r"(create|update|delete|approve|reject)_[a-z0-9_]+", name)
            or not isinstance(tool.get("permission"), str)
            or not tool.get("permission")
            or not isinstance(spec.get("description"), str)
            or not spec.get("description")
            or not isinstance(spec.get("readback"), str)
            or not re.fullmatch(
                r"[a-z0-9_-]+(?:/(?:[a-z0-9_-]+|\{[a-z_]+(?::int)?\}))+", spec["readback"]
            )
            or "{" not in spec["readback"]
            or not isinstance(spec.get("permissions"), list)
        ):
            continue
        permissions = spec.get("permissions", [])
        if isinstance(permissions, list) and all(isinstance(g, str) and g for g in permissions):
            valid[name] = spec
    counts = Counter((v["method"], v["path"]) for v in valid.values())
    return {k: v for k, v in valid.items() if counts[v["method"], v["path"]] == 1}


def _schema(route, spec):
    properties, required = {}, []
    for field in get_flat_params(route.dependant):
        if field.field_info.in_.value not in ("path", "query") or field.alias in {
            "tenant_id",
            "user_id",
            "session_id",
            "owner_id",
            "mod_id",
            "body",
            "_runtime_context",
        }:
            return None
        properties[field.alias] = TypeAdapter(field.field_info.rebuild_annotation()).json_schema()
        if field.field_info.is_required():
            required.append(field.alias)
    schema = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    if route.dependant.body_params:
        if spec["read_only"] or len(route.dependant.body_params) != 1:
            return None
        body = TypeAdapter(
            route.dependant.body_params[0].field_info.rebuild_annotation()
        ).json_schema()
        if body.get("type") != "object" and not body.get("$defs"):
            return None
        if not body.get("properties") and not body.get("$defs"):
            body = spec.get("body")
            if not isinstance(body, dict) or body.get("additionalProperties") is not False:
                return None
        if "$defs" in body:
            schema["$defs"] = body.pop("$defs")
        properties["body"] = body
        required.append("body")
    return schema


def restore_session_tools(context):
    """A still-valid session may outlive the HTTP routers of the previous host."""
    if not context or not context.get("_actor_authorization") or _worker_app.get() is not None:
        return
    from app.enterprise.mod_entitlements import enterprise_mod_filter_active
    from app.fastapi_app.factory import current_fastapi_app
    from app.infrastructure.mods.install_receipts import query_revision
    from app.infrastructure.mods.mod_manager import (
        get_mod_manager,
        mount_entitled_client_mod_api_routes,
    )

    app = current_fastapi_app()
    if app is None or query_revision.get() or not enterprise_mod_filter_active():
        return
    manager = get_mod_manager()
    state = Path(manager.mods_root) / ".install-receipts"
    missing = {p.parent.name for p in state.glob("*/receipt.json")} - manager._http_routes_registered
    if not missing:
        return
    from app.enterprise.private_delivery_binding import load_session_private_delivery_binding

    try:
        sid = _request(context).headers["x-session-id"]
    except (KeyError, HTTPException, PermissionError):
        return
    if missing.intersection(load_session_private_delivery_binding(sid).get("mod_ids", ())):
        mount_entitled_client_mod_api_routes(app, sid)


def mount_installed_tools(meta):
    """Use the same activation path for mobile, desktop and manager installs."""
    from app.fastapi_app.factory import current_fastapi_app
    from app.infrastructure.mods.mod_manager import ensure_mod_api_ready

    if not meta or not meta.ai_tools or current_fastapi_app() is None:
        return True
    actions = _actions(meta)
    if not actions or not ensure_mod_api_ready(meta.id):
        return False
    return (
        actions.keys()
        == discover_mod_tool_declarations(meta.id)
        .get("mod__" + meta.id, {})
        .get("actions", {})
        .keys()
    )


def _mounted(only=None):
    from app.infrastructure.mods.management.paths import is_mods_disabled
    from app.infrastructure.mods.mod_manager import get_mod_manager

    if is_mods_disabled():
        return
    manager = get_mod_manager()
    for mid, bindings in tuple(manager._mounted_mod_routes.items()):
        if only and mid != only:
            continue
        meta = manager.get_mod(mid)
        # An enterprise worker may also bootstrap the host app. Only expose the
        # private router bound to this worker's verified revision.
        if (worker := _worker_app.get()) is not None:
            if worker not in bindings:
                continue
            bindings = {worker: bindings[worker]}
        if not meta or mid not in manager._http_routes_registered or len(bindings) != 1:
            continue
        actions = _actions(meta)
        if not actions:
            continue
        app, routes = next(iter(bindings.items()))
        live = {id(r) for r in app.router.routes}
        active = list(iter_effective_routes([r for r in routes if id(r) in live]))
        for name, spec in actions.items():
            if (
                not spec["read_only"]
                and sum(
                    "GET" in (r.methods or ()) and r.path == f"/api/mod/{mid}/" + spec["readback"]
                    for r in active
                )
                != 1
            ):
                continue
            matches = [
                r
                for r in active
                if spec["method"] in (r.methods or ())
                and r.path == f"/api/mod/{mid}/" + spec["path"]
            ]
            if (
                len(matches) == 1
                and matches[0].include_in_schema
                and hasattr(matches[0].original_route, "dependant")
            ):
                yield mid, meta, app, matches[0], name


def discover_mod_tool_declarations(only=None):
    result = {}
    for mid, meta, _, route, action in _mounted(only):
        spec = _contract(meta)["actions"][action]
        schema = _schema(route.original_route, spec)
        if schema is None:
            continue
        tool = result.setdefault(
            "mod__" + mid,
            {"mod_id": mid, "owner_mod_id": mid, "description": meta.name, "actions": {}},
        )
        tool["actions"][action] = {
            "risk": spec["risk"],
            "read_only": spec["read_only"],
            "idempotent": spec["read_only"],
            "input_schema": schema,
            "description": meta.name + " " + (spec.get("description") or "查询 " + action[6:]),
            "version": meta.version,
        }
    return result


def merge_mod_tools(registry):
    return discover_mod_tool_declarations() | registry


def _request(context):
    from app.application.market_llm.authentication import authenticated_agent_session_id

    sid = authenticated_agent_session_id(context)
    actor = context["_actor_authorization"]
    if actor["execution_tenant_id"] != actor["tenant_id"]:
        raise PermissionError
    return Request(
        {"type": "http", "method": "GET", "path": "/", "headers": [(b"x-session-id", sid.encode())]}
    )


def authorize(request, mid):
    from app.infrastructure.mods.install_receipts import query_revision
    from app.infrastructure.mods.mod_manager import get_mod_manager
    from app.mod_sdk.runtime_frontend import authorized_install

    manager = get_mod_manager()
    meta = manager.get_mod(mid)
    path = meta.mod_path if meta else manager.resolve_mod_directory(mid)
    if not path:
        raise PermissionError
    root = Path(path).resolve()
    shipped = Path(__file__).resolve().parents[3] / "mods"
    if mid == "xcagi-erp-domain-bridge" and root == shipped / "bridge" / mid:
        return (mid, "bridge", "")
    install, _, _ = authorized_install(request, mid, active=True)
    revision = (mid, install["package_sha256"], install["runtime_process_id"])
    if (
        install["runtime_status"] != "running"
        or str(root) != install["installed_root"]
        or (query_revision.get() and revision not in query_revision.get())
    ):
        raise PermissionError
    return revision


def capture_revision(step, context):
    mid = step.tool_id[5:]
    if not any(action == step.action for *_, action in _mounted(mid)):
        raise PermissionError
    return _authorized_revisions(mid, _request(context))


def _authorized_revisions(mid, request):
    from xcagi_core import dependency_order

    from app.infrastructure.mods.manifest import is_host_dependency
    from app.infrastructure.mods.mod_manager import get_mod_manager

    graph = {}
    pending = [mid]
    while pending:
        key = pending.pop()
        meta = get_mod_manager().get_mod(key)
        if not meta:
            raise PermissionError
        graph[key] = [dep for dep in meta.dependencies if not is_host_dependency(dep)]
        pending.extend(dep for dep in graph[key] if dep not in graph)
    return [authorize(request, key) for key in dependency_order(graph, mod_activation=False)]


def restore_revision(snapshot, context):
    from fastapi import FastAPI

    from app.enterprise.mod_entitlements import restore_entitlements_from_session_row
    from app.infrastructure.mods.install_receipts import query_revision
    from app.infrastructure.mods.mod_auth import ModContextMiddleware
    from app.infrastructure.mods.mod_manager import (
        _register_single_mod_http_routes,
        get_mod_manager,
    )

    # Only called in the single-use spawned worker, never from tool parameters.
    *dependencies, revision = snapshot
    mid = revision[0]
    query_revision.set(tuple(tuple(item) for item in snapshot))
    request = _request(context)
    restore_entitlements_from_session_row(request.headers["x-session-id"])
    authorize(request, mid)
    app = FastAPI()
    app.add_middleware(ModContextMiddleware)
    manager = get_mod_manager()
    for dep in dependencies:
        if authorize(request, dep[0]) != tuple(dep) or not manager.load_mod(dep[0]):
            raise PermissionError
    if not _register_single_mod_http_routes(app, manager, mid) or authorize(request, mid) != tuple(
        revision
    ):
        raise PermissionError
    _worker_app.set(app)


def visible_actions(context, ids, actor, permissions):
    from app.application.tenant_rbac_policy import owner_permission_for_user
    from app.infrastructure.mods.mod_manager import get_mod_manager
    from app.mod_sdk.owner_workspace import module_read_permissions

    if not ids:
        return set()
    try:
        request = _request(context)
    except (PermissionError, HTTPException):
        return set()
    visible = set()
    for mid in ids:
        try:
            _authorized_revisions(mid, request)
            tool_id = "mod__" + mid
            grants = set(permissions or ())
            meta = get_mod_manager().get_mod(mid)
            if not meta:
                continue
            tool = _contract(meta)
            grant = tool.get("permission", "session")
            actions = _actions(meta)
            for action in ids[mid]:
                spec = actions.get(action)
                if not spec:
                    continue
                if spec.get("owner_only") and not owner_permission_for_user(actor):
                    continue
                if permissions is not None:
                    if not set(spec.get("permissions", [])) <= grants:
                        continue
                    if grant != "session" and grant not in grants:
                        scope = dict(request.scope, path=f"/api/mod/{mid}/")
                        if not spec["read_only"] or (
                            grant not in module_read_permissions(Request(scope), actor, grants, mid)
                            and not (
                                tool.get("owner_read") is True and owner_permission_for_user(actor)
                            )
                        ):
                            continue
                visible.add((tool_id, action))
        except (HTTPException, PermissionError, ValueError):
            continue
    return visible


async def _invoke(app, request, method, path, query=None, body=None):
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost", trust_env=False
    ) as client:
        response = await client.request(
            method, path, params=query, json=body, headers=request.headers
        )
    if response.is_success and response.headers.get("content-type", "").startswith(
        "application/json"
    ):
        data = response.json()
        return (
            data
            if isinstance(data, dict) and "success" in data
            else {"success": True, "data": data}
        )
    return {
        "success": False,
        "error_code": "mod_query_failed",
        "status": response.status_code,
    }


def verify_mod_effect(step, output, context):
    from app.application.capability_catalog import authorized_tool_specs
    from app.domain.shared_services.tools_workflow_dispatch import _run_awaitable
    from app.domain.task_lifecycle.verification_receipt_shape import _report

    mid = step.tool_id[5:]
    data = output.get("data")
    if isinstance(data, dict) and (step.tool_id, step.action) in authorized_tool_specs(context):
        for _, meta, app, _, name in _mounted(mid):
            if name != step.action:
                continue
            spec = _actions(meta)[name]
            path = spec["readback"]
            for field in re.findall(r"\{([a-z_]+)(?::int)?\}", path):
                value = data.get(spec.get("identity", {}).get(field, "id"))
                if (
                    type(value) not in (str, int)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]+", str(value))
                    or str(step.params.get(field, value)) != str(value)
                ):
                    return _report("failed", "mod_identity_mismatch", mid)
                path = re.sub(r"\{" + field + r"(?::int)?\}", str(value), path)
            request = _request(context)
            authorize(request, mid)
            result = _run_awaitable(_invoke(app, request, "GET", f"/api/mod/{mid}/" + path))
            if not result.get("success") or "data" not in result:
                break
            row = result["data"]
            if spec.get("collection"):
                rows = row.get(spec["collection"]) if isinstance(row, dict) else None
                if not isinstance(rows, list):
                    break
                row = rows[0] if rows else None
            if spec["method"] == "DELETE":
                matched = row is None and not spec.get("collection")
            else:
                matched = (
                    isinstance(row, dict)
                    and len(data) > 1
                    and all(k in row and row[k] == v for k, v in data.items())
                )
            if matched:
                return _report(
                    "verified", "mod_result_verified", mid, action=name, version=meta.version
                )
            return _report("failed", "mod_result_mismatch", mid)
    return _report("inconclusive", "mod_readback_unavailable", mid)


async def execute_mod_action(tool_id, action, params, context, *, managed=False):
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call

    checked = validate_tool_call(tool_id, action, params, require_exact_input=True)
    if not checked.ok:
        return {"success": False, "error_code": checked.error_code, "message": checked.message}
    denied = actor_tool_denial(tool_id, action, context, params)
    if denied:
        return denied
    from app.application.capability_catalog import authorized_tool_specs

    if (tool_id, action) not in authorized_tool_specs(
        context, specs={(tool_id, action): checked.spec}
    ):
        return {"success": False, "error_code": "mod_permission_denied"}
    for mid, meta, app, route, name in _mounted(tool_id[5:]):
        if tool_id != "mod__" + mid or name != action:
            continue
        if (context.get("_mod_authorization") or {}).get("mod_id", mid) != mid:
            break
        try:
            request = _request(context)
            authorize(request, mid)
            spec = _actions(meta)[action]
            if not spec["read_only"] and not managed:
                return {"success": False, "error_code": "approval_scope_required"}
            query = dict(params)
            body = query.pop("body", None)
            path = route.path
            for field in route.original_route.dependant.path_params:
                value = str(query.pop(field.alias, ""))
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
                    return {"success": False, "error_code": "invalid_path_parameter"}
                path = re.sub(r"\{" + re.escape(field.alias) + r"(?::int)?\}", value, path)
            return await _invoke(app, request, spec["method"], path, query, body)
        except (PermissionError, HTTPException, ValueError):
            break
    return {
        "success": False,
        "error_code": "mod_unavailable",
        "message": "模块未加载或账号权限已变更",
    }


def mod_capability_cards(mod_id: str, runtime_context: dict[str, Any] | None = None):
    from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2
    from app.application.capability_catalog import authorized_tool_specs

    tid = "mod__" + mod_id
    actions = [
        {
            "action": name,
            "risk": s.risk,
            "read_only": s.read_only,
            "idempotent": s.idempotent,
            "required_params": s.required_params,
            "description": s.description,
            "schema_digest": s.schema_digest,
        }
        for (tool, name), s in authorized_tool_specs(
            runtime_context or {}, specs=build_tool_specs_v2(tool_id=tid)
        ).items()
        if tool == tid
    ]
    tools = (
        [{"tool_id": tid, "description": actions[0]["description"], "actions": actions}]
        if actions
        else []
    )
    return {"mod_id": mod_id, "capability_count": len(actions), "tools": tools}
