"""Employee workspace gate. Denies apply to every path, scopes to writes and outputs."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from xcagi_core import EmployeePathGlob, employee_glob_pattern, employee_workspace_paths

from app.application.employee_runtime.tool_scope import _as_dict, is_read_only

_glob_to_regex = employee_glob_pattern
_extract_paths = employee_workspace_paths
_compiled = lru_cache(maxsize=32)(EmployeePathGlob)


def _compile_globs(globs: list[str]) -> list[EmployeePathGlob]:
    # Never discard an unrepresentable restriction and grant broader access.
    return [_compiled(text) for item in globs or () if (text := str(item).strip())]


def _matches_any(rel_path: str, patterns: list[EmployeePathGlob]) -> bool:
    return any(pattern.matches(rel_path) for pattern in patterns)


def _workspace_policy(manifest: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    v2 = _as_dict(manifest.get("employee_config_v2"))
    return _as_dict(config.get("workspace_policy")) or _as_dict(v2.get("workspace_policy"))


def _normalize_rel(path: str, workspace_root: str | None) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    p = Path(raw)
    if workspace_root:
        try:
            root = Path(workspace_root).resolve()
            return (root / p).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            # An absolute marker also covers a relative symlink escaping root.
            # A broad glob such as ** must never turn this into an allowed path.
            return p.absolute().as_posix()
    return p.as_posix()


def build_employee_gate(
    employee_id: str,
    manifest: dict[str, Any],
    config: dict[str, Any],
    workspace_root: str | None,
):
    """构造员工工作空间 gate；无可强制项时返回 None（零开销）。"""
    # An execution override can narrow, but never erase, the pack's policy.
    policies = (_workspace_policy(manifest, {}), _workspace_policy({}, config))
    scopes = [
        compiled
        for policy in policies
        if (compiled := _compile_globs(policy.get("scope_globs") or []))
    ]
    forbidden = [
        pattern
        for policy in policies
        for pattern in _compile_globs(policy.get("forbidden_globs") or [])
    ]
    read_only = is_read_only(manifest, config)

    if not scopes and not forbidden and not read_only:
        return None

    def gate(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        from resources.config.risk_actions_loader import list_write_tools

        name = str(tool_name or "").strip()
        is_write = name in list_write_tools()
        if name == "execute_erp_capability":
            from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

            name = str(args.get("tool_id") or "")
            spec = get_tool_action_spec(name, str(args.get("action") or ""))
            if spec is None or not isinstance(args.get("params"), dict):
                return {"ok": False, "reason": "员工工具缺少已登记的动作契约"}
            is_write = not spec.read_only
            args = args["params"]
        if read_only and is_write:
            return {"ok": False, "reason": f"员工 {employee_id} 为只读，禁止写库工具 {name}"}

        enforce_scope = is_write or name == "generate_office_document"
        for raw_path, is_output in _extract_paths(args):
            rel = _normalize_rel(raw_path, workspace_root)
            if not rel:
                continue
            if forbidden and _matches_any(rel, forbidden):
                return {"ok": False, "reason": f"路径 {raw_path} 命中 forbidden_globs（禁止访问）"}
            if not scopes or not (enforce_scope or is_output):
                continue
            path = Path(rel)
            if path.is_absolute() or ".." in path.parts or not all(
                _matches_any(rel, scope) for scope in scopes
            ):
                return {
                    "ok": False,
                    "reason": f"写入路径 {raw_path} 不在 scope_globs 允许范围内",
                }
        return {"ok": True}

    return gate


__all__ = ["build_employee_gate"]
