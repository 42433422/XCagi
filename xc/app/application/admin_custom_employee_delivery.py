"""管理端直接发送定制员工到指定账号。

管理端在用户详情页可直接选择本机已安装的定制员工包并发送给目标账号，
无需客户先发起定制工单。发送动作负责：

- 将员工包标记为本机租户已装（企业端员工工作台可见）；
- 向目标账号的本机会话写入定制员工权益；
- 持久化管理端发送记录，供新会话/权益刷新继续生效；
- 在私有交付账本中把该账号的员工轨节点推进到已交付。
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any

logger = logging.getLogger(__name__)

_MOD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,95}$")
_ASSIGNMENTS_LOCK = RLock()
_SKIP_PACK_IDS = frozenset({"xcagi-host-foundation-employee"})
_DELIVER_STEPS = ("testing", "acceptance", "delivered")


def _assignments_path() -> Path:
    from app.desktop_runtime.desktop_runtime_paths import get_desktop_data_dir

    return get_desktop_data_dir() / "data" / "admin_custom_employee_deliveries.json"


def _read_assignments() -> list[dict[str, Any]]:
    path = _assignments_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return []
    rows = raw.get("assignments") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows if isinstance(row, dict)]


def _write_assignments(rows: list[dict[str, Any]]) -> None:
    path = _assignments_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps({"schema_version": 1, "assignments": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _market_id(value: Any) -> int:
    try:
        uid = int(value)
    except (TypeError, ValueError):
        return 0
    return uid if uid > 0 else 0


def list_admin_employee_assignments(
    market_user_id: int | None = None,
    username: str = "",
) -> list[dict[str, Any]]:
    target_id = _market_id(market_user_id)
    target_name = str(username or "").strip().casefold()
    if target_id <= 0 and not target_name:
        return _read_assignments()
    result: list[dict[str, Any]] = []
    for row in _read_assignments():
        row_id = _market_id(row.get("market_user_id"))
        row_name = str(row.get("username") or "").strip().casefold()
        if (target_id > 0 and row_id == target_id) or (target_name and row_name == target_name):
            result.append(row)
    return result


def assigned_custom_mod_ids(
    market_user_id: int | None = None,
    username: str = "",
) -> set[str]:
    return {
        str(row.get("mod_id") or "").strip()
        for row in list_admin_employee_assignments(market_user_id, username)
        if str(row.get("mod_id") or "").strip()
    }


def installed_custom_employee_packs() -> list[dict[str, Any]]:
    from app.infrastructure.mods.employee_registry import get_employee_registry
    from app.infrastructure.mods.mod_manager import get_mod_manager
    from app.mod_sdk.tenant_employee_packs import tenant_owned_pack_ids

    manager = get_mod_manager()
    registry = get_employee_registry(getattr(manager, "mods_root", ""))
    owned = tenant_owned_pack_ids()
    rows: list[dict[str, Any]] = []
    for row in registry.list_for_mods_api():
        pack_id = str(row.get("id") or "").strip()
        if not pack_id or pack_id in _SKIP_PACK_IDS:
            continue
        employees = [
            {
                "id": str(item.get("id") or "").strip(),
                "label": str(item.get("label") or item.get("id") or "").strip(),
            }
            for item in (row.get("workflow_employees") or [])
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ]
        rows.append(
            {
                "id": pack_id,
                "name": str(row.get("name") or pack_id),
                "version": str(row.get("version") or ""),
                "type": "employee_pack",
                "tenant_owned": pack_id in owned,
                "employees": employees,
            }
        )
    return rows


def _employee_node_id(pack: dict[str, Any], mod_id: str) -> str:
    employees = pack.get("employees") or []
    if isinstance(employees, list) and employees:
        first = employees[0] if isinstance(employees[0], dict) else {}
        nid = str(first.get("id") or "").strip()
        if nid:
            return nid
    return mod_id


def _grant_local_sessions(mod_id: str, market_user_id: int, username: str) -> dict[str, Any]:
    from sqlalchemy import or_

    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.enterprise.mod_entitlements import _session_row_db_context

    target_name = str(username or "").strip()
    local_user_ids: list[int] = []
    local_usernames: list[str] = []
    updated_sessions = 0
    with _session_row_db_context() as db:
        candidates = db.query(User).filter(
            or_(
                User.market_user_id == market_user_id,
                User.username == target_name if target_name else False,
            )
        ).all()
        for user in candidates:
            local_user_ids.append(int(user.id))
            local_usernames.append(str(user.username or ""))
        if not candidates and target_name:
            user = db.query(User).filter(User.username == target_name).first()
            if user is not None:
                local_user_ids.append(int(user.id))
                local_usernames.append(str(user.username or ""))
        if local_user_ids:
            sessions = (
                db.query(UserSession).filter(UserSession.user_id.in_(local_user_ids)).all()
            )
            for session_row in sessions:
                try:
                    current = json.loads(session_row.entitled_mod_ids_json or "[]")
                except (TypeError, json.JSONDecodeError):
                    current = []
                ids = {str(x) for x in current if isinstance(x, str) and str(x).strip()}
                if mod_id in ids:
                    continue
                ids.add(mod_id)
                session_row.entitled_mod_ids_json = json.dumps(sorted(ids), ensure_ascii=False)
                updated_sessions += 1
            if updated_sessions:
                db.commit()
    return {
        "local_user_ids": local_user_ids,
        "local_usernames": local_usernames,
        "updated_sessions": updated_sessions,
    }


def _advance_employee_track(
    market_user_id: int,
    username: str,
    mod_id: str,
    pack: dict[str, Any],
    node_id: str,
    note: str,
) -> dict[str, Any]:
    from app.application.private_mod_delivery_app import (
        account_scope,
        project_state,
        set_node_status,
        set_track_status,
    )
    from app.mod_sdk.customer_delivery import track_nodes_for_custom_mod

    scope = account_scope(market_user_id, username)
    name = str(pack.get("name") or mod_id)
    version = str(pack.get("version") or "")
    project = project_state(scope, mod_id, name=name, version=version)
    track = (project.get("tracks") or {}).get("employees") or {}
    nodes = track.get("nodes") if isinstance(track, dict) else {}
    node = nodes.get(node_id) if isinstance(nodes, dict) else None
    current = str((node or {}).get("status") or "production")
    if current != "delivered":
        route = {
            "production": "testing",
            "rework": "testing",
            "testing": "acceptance",
            "acceptance": "delivered",
        }
        guard = 0
        while current != "delivered" and guard < 4:
            nxt = route.get(current)
            if not nxt:
                break
            set_node_status(
                scope,
                mod_id,
                "employees",
                node_id,
                nxt,
                note=note if nxt == "delivered" else "",
                name=name,
                version=version,
            )
            current = nxt
            guard += 1

    # 纯员工包没有业务模块节点时，模块轨随员工交付一并完成；
    # 若后续登记了业务模块节点则保持模块轨原状，避免虚报整项目已交付。
    declared_modules = (track_nodes_for_custom_mod(mod_id) or {}).get("modules") or []
    if not declared_modules:
        modules_status = str(
            (((project.get("tracks") or {}).get("modules") or {}).get("status") or "production")
        )
        route = {
            "production": "testing",
            "rework": "testing",
            "testing": "acceptance",
            "acceptance": "delivered",
        }
        guard = 0
        while modules_status != "delivered" and guard < 4:
            nxt = route.get(modules_status)
            if not nxt:
                break
            set_track_status(
                scope,
                mod_id,
                "modules",
                nxt,
                note=note if nxt == "delivered" else "",
                name=name,
                version=version,
            )
            modules_status = nxt
            guard += 1
    try:
        from app.application.private_mod_delivery_context import _schedule_delivery_outbox_push

        _schedule_delivery_outbox_push()
    except Exception:  # noqa: BLE001 - 推送失败不影响管理端直接发送
        logger.debug("admin employee delivery outbox push failed", exc_info=True)
    return {
        "scope": scope,
        "node_id": node_id,
        "status": current,
        "status_label": "已交付" if current == "delivered" else current,
    }


def send_custom_employee(
    market_user_id: int,
    mod_id: str,
    *,
    username: str = "",
    note: str = "",
    sent_by: str = "admin",
) -> dict[str, Any]:
    target_id = _market_id(market_user_id)
    if target_id <= 0:
        raise ValueError("缺少目标市场用户 id")
    mod = str(mod_id or "").strip()
    if not _MOD_ID_RE.fullmatch(mod):
        raise ValueError("定制员工 id 格式无效")
    packs = {str(row["id"]): row for row in installed_custom_employee_packs()}
    pack = packs.get(mod)
    if pack is None:
        raise LookupError(f"本机未安装定制员工包：{mod}")

    from app.mod_sdk.tenant_employee_packs import mark_tenant_owned_pack

    grants = _grant_local_sessions(mod, target_id, username)
    if not grants["local_user_ids"]:
        raise LookupError("目标账号未在本机注册，无法直接发送定制员工；请使用该账号所在主机管理端或走私有交付定制工单")
    mark_tenant_owned_pack(mod)
    resolved_username = str(username or "").strip() or (
        grants["local_usernames"][0] if grants["local_usernames"] else ""
    )
    sent_at = datetime.now(UTC).isoformat(timespec="seconds")
    clean_note = str(note or "").strip()[:500]
    assignment = {
        "market_user_id": target_id,
        "username": resolved_username,
        "mod_id": mod,
        "name": str(pack.get("name") or mod),
        "version": str(pack.get("version") or ""),
        "sent_by": str(sent_by or "admin").strip()[:80] or "admin",
        "sent_at": sent_at,
        "note": clean_note,
    }
    with _ASSIGNMENTS_LOCK:
        rows = [
            row
            for row in _read_assignments()
            if not (
                _market_id(row.get("market_user_id")) == target_id
                and str(row.get("mod_id") or "").strip() == mod
            )
        ]
        rows.append(assignment)
        _write_assignments(rows)

    node_id = _employee_node_id(pack, mod)
    delivery = _advance_employee_track(
        target_id,
        resolved_username,
        mod,
        pack,
        node_id,
        clean_note or "管理端直接发送定制员工",
    )
    return {
        "delivered": True,
        "market_user_id": target_id,
        "username": resolved_username,
        "mod_id": mod,
        "employee_id": node_id,
        "name": assignment["name"],
        "version": assignment["version"],
        "tenant_owned": True,
        "updated_sessions": grants["updated_sessions"],
        "local_user_ids": grants["local_user_ids"],
        "assignment": assignment,
        "track": delivery,
    }


__all__ = [
    "assigned_custom_mod_ids",
    "installed_custom_employee_packs",
    "list_admin_employee_assignments",
    "send_custom_employee",
]
