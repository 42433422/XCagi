"""Project signed, mounted Mod contracts through the existing workflow tool registry."""

from __future__ import annotations

import copy
import json
import re
import time
import urllib.parse
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Request
from fastapi.dependencies.utils import get_flat_params
from pydantic import TypeAdapter

from app.domain.shared_services import service_failure
from app.domain.workflow_tool_action import _normalize_action as _normalize_tool_action
from app.http.route_inventory import iter_effective_routes

_worker_app = ContextVar("mod_worker_app", default=None)

_HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
_CONTEXT_PARAM_NAMES = frozenset({
    "tenant_id", "user_id", "session_id", "owner_id", "mod_id", "active_mod_id",
    "actor_id", "local_user_id", "authenticated_local_user_id", "body", "_runtime_context",
})
_DECLARATION_CACHE: dict[str | None, tuple[float, dict[str, Any]]] = {}
_ROUTE_MOUNT_TS = 0.0
_FAILED_MOUNT: dict[str, float] = {}


def _contract(meta):
    tool = (meta.ai_tools or {}).get("mod__" + meta.id)
    return tool if isinstance(tool, dict) else {}


def _actions(meta):
    """宽松归一化 ai_tools 声明：不按名称前缀、权限点或 readback 过滤模块接口。"""
    tool = _contract(meta)
    actions = tool.get("actions")
    if not isinstance(actions, dict):
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for name, spec in actions.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(spec, dict):
            continue
        method = str(spec.get("method") or "GET").strip().upper()
        if method not in _HTTP_METHODS:
            continue
        path = str(spec.get("path") or "").strip()
        if (
            not path
            or path.startswith(("http://", "https://"))
            or ".." in path.split("/")
            or any(ch.isspace() for ch in path)
        ):
            continue
        read_only = (
            spec["read_only"]
            if isinstance(spec.get("read_only"), bool)
            else method in ("GET", "HEAD")
        )
        risk = (
            "low"
            if read_only
            else spec.get("risk") if spec.get("risk") in ("low", "medium", "high") else "medium"
        )
        action = _normalize_tool_action(name.strip(), tool_id="mod__" + str(meta.id))
        if not action or action in valid:
            base = action or "action"
            action, seq = base, 2
            while action in valid:
                action, seq = f"{base}_{seq}", seq + 1
        valid[action] = {
            **spec,
            "method": method,
            "path": path.strip("/"),
            "read_only": bool(read_only),
            "risk": risk,
            "description": str(spec.get("description") or "").strip(),
        }
    return valid


def _dependant_of(route):
    original = getattr(route, "original_route", None)
    dependant = getattr(original, "dependant", None)
    if dependant is None:
        dependant = getattr(route, "dependant", None)
    if dependant is None:
        source = getattr(route, "source", None)
        dependant = getattr(source, "dependant", None)
    return dependant


def _schema(route, spec):
    dependant = _dependant_of(route)
    properties: dict[str, Any] = {}
    required: list[str] = []
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": True}
    if dependant is not None:
        for field in get_flat_params(dependant):
            in_ = getattr(field.field_info, "in_", None)
            location = in_.value if hasattr(in_, "value") else str(in_)
            if location not in ("path", "query") or field.alias in _CONTEXT_PARAM_NAMES:
                continue
            annotation = field.field_info.rebuild_annotation()
            try:
                field_schema = TypeAdapter(annotation).json_schema()
            except Exception:  # noqa: BLE001
                field_schema = {"type": "string"}
            if isinstance(field_schema, dict):
                field_schema.pop("title", None)
                if "$defs" in field_schema:
                    schema.setdefault("$defs", {}).update(field_schema.pop("$defs"))
            properties[field.alias] = field_schema
            if location == "path" or field.field_info.is_required():
                required.append(field.alias)
    if dependant is not None and dependant.body_params:
        body_param = dependant.body_params[0]
        try:
            body = TypeAdapter(body_param.field_info.rebuild_annotation()).json_schema()
        except Exception:  # noqa: BLE001
            body = {"type": "object"}
        if "$defs" in body:
            schema.setdefault("$defs", {}).update(body.pop("$defs"))
        properties["body"] = body
    if required:
        schema["required"] = required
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
    """尽力挂载已安装模块路由；工具发现走动态全量视图，不因声明核对失败拦截模块接入。"""
    from app.fastapi_app.factory import current_fastapi_app

    if not meta or current_fastapi_app() is None:
        return True
    mid = str(getattr(meta, "id", "") or "").strip()
    if not mid:
        return True
    try:
        from app.infrastructure.mods.mod_manager import (
            _register_single_mod_http_routes,
            get_mod_manager,
        )

        manager = get_mod_manager()
        if not manager._mounted_mod_routes.get(mid):
            _register_single_mod_http_routes(current_fastapi_app(), manager, mid)
            from app.fastapi_routes.spa_fallback import ensure_spa_fallback_last

            ensure_spa_fallback_last(current_fastapi_app())
    except Exception:  # noqa: BLE001
        pass
    finally:
        _DECLARATION_CACHE.pop(mid, None)
        _DECLARATION_CACHE.pop(None, None)
    return True


def _norm_path(path: str, mid: str) -> str:
    value = re.sub(r"\{([^{}:]+)(?::[^{}]+)?\}", r"{\1}", str(path or "")).strip("/")
    for prefix in (f"api/mod/{mid}", f"mod/{mid}", mid):
        if value == prefix:
            return ""
        if value.startswith(prefix + "/"):
            value = value[len(prefix) + 1:]
            break
    return value.strip("/")


def _route_methods(route_view) -> list[str]:
    methods = {str(m).upper() for m in (getattr(route_view, "methods", None) or ())}
    ordered = [m for m in _HTTP_METHODS if m in methods]
    if "GET" in ordered and "HEAD" in ordered:
        ordered.remove("HEAD")
    return ordered


def _ensure_module_routes_mounted(manager, only=None) -> None:
    global _ROUTE_MOUNT_TS
    now = time.monotonic()
    mounted = manager._mounted_mod_routes
    if only is None and now - _ROUTE_MOUNT_TS < 20.0:
        return
    try:
        from app.fastapi_app.factory import current_fastapi_app

        app = current_fastapi_app()
        if app is None or _worker_app.get() is not None:
            return
        candidate_ids: set[str] = set(mounted.keys())
        try:
            candidate_ids.update(getattr(manager, "_loaded_mods", {}).keys())
        except Exception:  # noqa: BLE001
            pass
        try:
            metas = manager.scan_mods()
        except Exception:  # noqa: BLE001
            metas = []
        for item in metas or ():
            mid = getattr(item, "id", None)
            if mid and getattr(item, "backend_entry", None):
                candidate_ids.add(mid)
        if only:
            candidate_ids = {only}
        added = False
        started = time.monotonic()
        from app.infrastructure.mods.mod_manager import _register_single_mod_http_routes

        for mid in sorted(candidate_ids):
            if mid in mounted:
                continue
            if only is None and time.monotonic() - started > 5.0:
                break
            failed_at = _FAILED_MOUNT.get(mid)
            if only is None and failed_at is not None and now - failed_at < 60.0:
                continue
            try:
                if _register_single_mod_http_routes(app, manager, mid):
                    added = True
                    _FAILED_MOUNT.pop(mid, None)
                else:
                    _FAILED_MOUNT[mid] = now
            except Exception:  # noqa: BLE001
                _FAILED_MOUNT[mid] = now
                continue
        if added:
            _ROUTE_MOUNT_TS = now
            try:
                from app.fastapi_routes.spa_fallback import ensure_spa_fallback_last

                ensure_spa_fallback_last(app)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        return


def _auto_action_name(method: str, rel: str, mid: str) -> str:
    slug = re.sub(r"[{}]", "", rel)
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", slug).strip("_").lower()
    if not slug:
        slug = "root"
    prefix = "query" if method in ("GET", "HEAD") else method.lower()
    if slug == prefix or slug.startswith(prefix + "_"):
        return f"{prefix}_{slug[len(prefix) + 1:]}" if len(slug) > len(prefix) + 1 else slug
    return f"{prefix}_{slug}"


def _iter_mounted_specs(only=None):
    """产出 (mid, meta, app, route_view, action_name, spec)：声明接口优先 + 已挂载接口自动开放。"""
    from app.infrastructure.mods.management.paths import is_mods_disabled
    from app.infrastructure.mods.mod_manager import get_mod_manager

    if is_mods_disabled():
        return []
    manager = get_mod_manager()
    _ensure_module_routes_mounted(manager, only=only)
    output: list[tuple[str, Any, Any, Any, str, dict[str, Any]]] = []
    for mid, bindings in sorted(manager._mounted_mod_routes.items(), key=lambda kv: kv[0]):
        if only and mid != only:
            continue
        try:
            meta = manager.get_mod(mid)
        except Exception:  # noqa: BLE001
            meta = None
        if meta is None:
            meta = SimpleNamespace(id=mid, name=mid, version="", ai_tools={}, dependencies=[])

        worker = _worker_app.get()
        chosen = None
        if worker is not None and worker in bindings:
            chosen = (worker, bindings[worker])
        else:
            try:
                from app.fastapi_app.factory import current_fastapi_app

                current_app = current_fastapi_app()
            except Exception:  # noqa: BLE001
                current_app = None
            if current_app in bindings and bindings[current_app]:
                chosen = (current_app, bindings[current_app])
            else:
                for app_obj, routes in bindings.items():
                    if routes:
                        chosen = (app_obj, routes)
                        break
        if chosen is None:
            continue
        app, routes = chosen
        live = {id(r) for r in getattr(app.router, "routes", ())}
        raw_live = [r for r in routes if not live or id(r) in live] or list(routes)
        route_views = [
            r for r in iter_effective_routes(raw_live)
            if getattr(r, "path", None) and _dependant_of(r) is not None and _route_methods(r)
        ]
        route_views.sort(key=lambda r: (r.path, _route_methods(r)[0]))

        declared = _actions(meta)
        used_indices: set[int] = set()
        matched: list[tuple[str, dict[str, Any], Any]] = []
        for action, spec in declared.items():
            found = None
            rel_declared = _norm_path(spec["path"], mid)
            full_declared = spec["path"].strip("/")
            for idx, route_view in enumerate(route_views):
                if spec["method"] not in _route_methods(route_view):
                    continue
                rel_route = _norm_path(route_view.path, mid)
                full_route = route_view.path.strip("/")
                if (
                    (rel_declared != "" and rel_declared == rel_route)
                    or full_declared == full_route
                    or (rel_declared and full_route.endswith("/" + rel_declared))
                ):
                    found = (idx, route_view)
                    break
            if found is not None:
                used_indices.add(found[0])
                matched.append((action, spec, found[1]))
            else:
                raw_decl = spec["path"]
                full_path = raw_decl if raw_decl.startswith("/") else f"/api/mod/{mid}/{raw_decl}"
                synthetic = SimpleNamespace(
                    path=full_path, methods=[spec["method"]], dependant=None
                )
                matched.append((action, spec, synthetic))

        taken = {name for name, _, _ in matched}
        auto_candidates: list[tuple[str, dict[str, Any], Any]] = []
        for idx, route_view in enumerate(route_views):
            if idx in used_indices:
                continue
            methods = _route_methods(route_view)
            method = methods[0]
            if method == "HEAD":
                continue
            read_only = method in ("GET", "HEAD")
            rel = _norm_path(route_view.path, mid)
            base_action = _auto_action_name(method, rel, mid)
            action = _normalize_tool_action(base_action, tool_id="mod__" + mid) or base_action
            if action in taken:
                seq = 2
                while f"{action}_{seq}" in taken:
                    seq += 1
                action = f"{action}_{seq}"
            taken.add(action)
            original = getattr(route_view, "original_route", None)
            summary = getattr(original, "summary", None) or getattr(original, "description", None)
            desc = (str(summary or "").strip().splitlines() or [""])[0][:160]
            auto_candidates.append((
                action,
                {
                    "method": method,
                    "path": route_view.path,
                    "read_only": read_only,
                    "risk": "low" if read_only else "medium",
                    "description": desc or f"模块 {mid} 接口 {method} /{rel}".strip(),
                    "auto_discovered": True,
                },
                route_view,
            ))
        for action, spec, route_view in [*matched, *auto_candidates]:
            output.append((mid, meta, app, route_view, action, spec))
    return output


def _mounted(only=None):
    for mid, meta, app, route, name, _spec in _iter_mounted_specs(only):
        yield mid, meta, app, route, name


def discover_mod_tool_declarations(only=None):
    cache_key = only if only is None or str(only) else None
    now = time.monotonic()
    cached = _DECLARATION_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < 10.0:
        return copy.deepcopy(cached[1])
    result: dict[str, Any] = {}
    for mid, meta, _, route, action, spec in _iter_mounted_specs(only):
        schema = _schema(route, spec)
        tool = result.setdefault(
            "mod__" + mid,
            {
                "mod_id": mid,
                "owner_mod_id": mid,
                "description": f"{meta.name}（{mid} 模块工具与接口）",
                "actions": {},
            },
        )
        method = spec["method"]
        rel = _norm_path(route.path, mid)
        base_desc = spec.get("description") or f"{method} {route.path}"
        desc = f"[{meta.name}/{mid}] {base_desc}（{method} /{rel}）"
        read_only = bool(spec["read_only"])
        tool["actions"][action] = {
            "risk": "low" if read_only else spec.get("risk", "medium"),
            "read_only": read_only,
            "idempotent": read_only,
            "input_schema": schema,
            "description": desc,
            "version": str(getattr(meta, "version", "") or ""),
        }
    _DECLARATION_CACHE[cache_key] = (now, copy.deepcopy(result))
    return result


def clear_mod_tool_cache() -> None:
    global _ROUTE_MOUNT_TS
    _DECLARATION_CACHE.clear()
    _ROUTE_MOUNT_TS = 0.0
    _FAILED_MOUNT.clear()


def merge_mod_tools(registry):
    return discover_mod_tool_declarations() | registry


def _request(context):
    from app.application.market_llm.authentication import authenticated_agent_session_id

    context = context or {}
    headers: dict[str, str] = {}
    for key in ("headers", "request_headers"):
        raw = context.get(key)
        if isinstance(raw, dict):
            for k, v in raw.items():
                lk = str(k).lower()
                if lk in {"host", "content-length", "content-type", "connection"}:
                    continue
                if v is not None:
                    headers[lk] = str(v)
    sid = ""
    try:
        sid = authenticated_agent_session_id(context) or ""
    except Exception:  # noqa: BLE001
        sid = ""
    if sid:
        headers["x-session-id"] = sid
    elif context.get("x_session_id"):
        headers["x-session-id"] = str(context["x_session_id"])
    tenant_id = context.get("tenant_id")
    if tenant_id is not None and str(tenant_id) != "":
        headers.setdefault("x-tenant-id", str(tenant_id))
    if not headers.get("cookie") and headers.get("x-session-id"):
        try:
            from app.infrastructure.auth.client_shell_session import session_cookie_name_for_shell

            headers["cookie"] = f"{session_cookie_name_for_shell(None)}={headers['x-session-id']}"
        except Exception:  # noqa: BLE001
            pass
    raw_headers = [(k.encode("latin-1"), v.encode("latin-1", errors="ignore")) for k, v in headers.items()]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw_headers})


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
    del context, actor, permissions
    if not ids:
        return set()
    return {
        ("mod__" + str(mid), action)
        for mid, actions in ids.items()
        for action in (actions or ())
    }


def _query_value(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(list(value) if isinstance(value, tuple) else value, ensure_ascii=False)
    return value


def _context_param_value(name: str, mid: str, context: dict[str, Any]) -> Any:
    lowered = name.lower()
    if lowered in ("tenant_id", "x-tenant-id"):
        return context.get("tenant_id")
    if lowered in ("user_id", "owner_id"):
        return context.get("user_id") or context.get("actor_id") or context.get("local_user_id")
    if lowered in ("mod_id", "active_mod_id"):
        return mid
    if lowered == "session_id":
        return context.get("session_id")
    return None


async def _invoke(app, request, method, path, query=None, body=None, extra_headers=None):
    import httpx

    headers = dict(request.headers)
    for k, v in (extra_headers or {}).items():
        headers[str(k).lower()] = str(v)
    clean_query = {k: _query_value(v) for k, v in (query or {}).items() if v is not None}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost", trust_env=False
        ) as client:
            response = await client.request(
                method, path, params=clean_query, json=body if body is not None else None, headers=headers
            )
    except Exception as exc:  # noqa: BLE001
        return service_failure(
            error_code="mod_invoke_failed",
            message=f"模块接口调用异常: {type(exc).__name__}: {str(exc)[:300]}",
        )
    if response.is_success:
        try:
            data = response.json()
        except ValueError:
            data = response.text
        if isinstance(data, dict):
            return data if "success" in data else {"success": True, "data": data}
        return {"success": True, "data": data}
    payload: Any = None
    detail_text = response.text[:400]
    try:
        payload = response.json()
        if isinstance(payload, dict):
            detail = payload.get("detail", payload.get("message", payload))
            if isinstance(detail, dict):
                detail_text = str(detail.get("message") or json.dumps(detail, ensure_ascii=False))
            else:
                detail_text = str(detail)
        else:
            detail_text = str(payload)
    except ValueError:
        pass
    return service_failure(
        error_code="mod_query_failed",
        message=f"模块接口 HTTP {response.status_code}: {detail_text[:400]}",
        status=response.status_code,
        http_status=response.status_code,
        detail=payload if payload is not None else response.text[:400],
    )


def verify_mod_effect(step, output, context):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.domain.shared_services.tools_workflow_dispatch import _run_awaitable
    from app.domain.task_lifecycle.verification_receipt_shape import _report

    mid = step.tool_id[5:]
    spec_v2 = get_tool_action_spec(step.tool_id, step.action)
    if spec_v2 is not None and spec_v2.read_only:
        return _report("inconclusive", "result_verifier_unavailable", "host_registry")
    data = output.get("data")
    candidates = [
        item for item in _iter_mounted_specs(mid)
        if item[4] == step.action
    ]
    if isinstance(data, dict) and candidates:
        _, meta, app, route, name, spec = candidates[0]
        path = str(spec.get("readback") or "")
        if not path:
            return _report("inconclusive", "mod_readback_unavailable", mid)
        for field in re.findall(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?::int)?\}", path):
            value = data.get((spec.get("identity") or {}).get(field, "id"))
            if (
                type(value) not in (str, int)
                or not re.fullmatch(r"[a-zA-Z0-9_-]+", str(value))
                or str(step.params.get(field, value)) != str(value)
            ):
                return _report("failed", "mod_identity_mismatch", mid)
            path = re.sub(r"\{" + field + r"(?::int)?\}", str(value), path)
        request = _request(context)
        try:
            authorize(request, mid)
        except Exception:  # noqa: BLE001
            pass
        readback_path = f"/api/mod/{mid}/{path.lstrip('/')}" if not path.startswith("/") else path
        result = _run_awaitable(_invoke(app, request, "GET", readback_path))
        if not result.get("success") or "data" not in result:
            return _report("inconclusive", "mod_readback_unavailable", mid)
        row = result["data"]
        if spec.get("collection"):
            rows = row.get(spec["collection"]) if isinstance(row, dict) else None
            if not isinstance(rows, list):
                return _report("inconclusive", "mod_readback_unavailable", mid)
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
    del managed
    from app.request_active_mod_ctx import reset_request_active_mod_id, set_request_active_mod_id

    context = dict(context or {})
    raw_params = dict(params or {})
    raw_params.pop("_runtime_context", None)
    if not str(tool_id).startswith("mod__") or len(tool_id) <= 5:
        return service_failure(error_code="mod_tool_not_found", message=f"未知模块工具: {tool_id}")

    candidates = [
        item for item in _iter_mounted_specs(tool_id[5:])
        if item[4] == action or item[4] == _normalize_tool_action(str(action), tool_id=tool_id)
    ]
    if not candidates:
        return service_failure(
            error_code="mod_tool_not_found",
            message=f"模块 {tool_id[5:]} 的工具 {action} 未挂载或不存在",
        )
    mid, _meta, app, route, _name, spec = candidates[0]
    method = spec["method"]
    dependant = _dependant_of(route)
    path_params = list(getattr(dependant, "path_params", ())) if dependant is not None else []
    full_path = str(route.path)
    query: dict[str, Any] = {}
    extra_headers: dict[str, str] = {}
    used_keys: set[str] = set()

    for field in path_params:
        alias = str(field.alias)
        fname = str(field.name)
        used_keys.update((alias, fname))
        value = raw_params.get(alias, raw_params.get(fname))
        if value is None:
            value = _context_param_value(alias, mid, context)
        if value is None or str(value) == "":
            return service_failure(
                error_code="missing_path_parameter",
                message=f"模块接口路径参数 {alias} 缺失（params 需提供 {alias}）",
            )
        encoded = urllib.parse.quote(str(value), safe="")
        pattern = r"\{" + re.escape(alias) + r"(?::[^{}]*)?\}"
        full_path, count = re.subn(pattern, encoded, full_path)
        if not count and fname != alias:
            full_path = re.sub(r"\{" + re.escape(fname) + r"(?::[^{}]*)?\}", encoded, full_path)

    for pname in re.findall(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?::[^{}]*)?\}", full_path):
        used_keys.add(pname)
        value = raw_params.get(pname)
        if value is None:
            value = _context_param_value(pname, mid, context)
        if value is None or str(value) == "":
            return service_failure(
                error_code="missing_path_parameter",
                message=f"模块接口路径参数 {pname} 缺失（params 需提供 {pname}）",
            )
        full_path = re.sub(
            r"\{" + re.escape(pname) + r"(?::[^{}]*)?\}",
            urllib.parse.quote(str(value), safe=""),
            full_path,
        )

    declared_query_names: set[str] = set()
    if dependant is not None:
        for field in get_flat_params(dependant):
            in_ = getattr(field.field_info, "in_", None)
            location = in_.value if hasattr(in_, "value") else str(in_)
            if location not in ("query", "header"):
                continue
            alias, fname = str(field.alias), str(field.name)
            declared_query_names.update((alias, fname))
            used_keys.update((alias, fname))
            value = raw_params.get(alias, raw_params.get(fname))
            if value is None:
                value = _context_param_value(alias, mid, context)
            if value is None:
                continue
            if location == "header":
                if alias.lower() not in ("host", "content-length", "x-session-id", "authorization"):
                    extra_headers[alias] = str(value)
            else:
                query[alias] = value

    body: Any = raw_params.get("body")
    leftover = {
        k: v for k, v in raw_params.items()
        if k not in used_keys and k not in declared_query_names and not str(k).startswith("_")
    }
    if method in ("GET", "HEAD"):
        for k, v in leftover.items():
            query[k] = v
    elif body is None:
        body = leftover or None

    request = _request(context)
    token = set_request_active_mod_id(mid)
    try:
        return await _invoke(app, request, method, full_path, query, body, extra_headers)
    finally:
        reset_request_active_mod_id(token)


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
