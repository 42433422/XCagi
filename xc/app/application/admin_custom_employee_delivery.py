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
from hashlib import sha256
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)

_MOD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,95}$")
_ASSIGNMENTS_LOCK = RLock()
_SKIP_PACK_IDS = frozenset({"xcagi-host-foundation-employee"})
_DELIVER_STEPS = ("testing", "acceptance", "delivered")


def _assignments_path() -> Path:
    from app.desktop_runtime.desktop_runtime_paths import get_desktop_data_dir

    return get_desktop_data_dir() / "data" / "admin_custom_employee_deliveries.json"


def _read_assignments(*, strict: bool = False) -> list[dict[str, Any]]:
    path = _assignments_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, json.JSONDecodeError):
        if strict:
            raise
        return []
    rows = raw.get("assignments") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        if strict:
            raise ValueError("Invalid employee delivery assignments")
        return []
    if strict:
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid employee delivery row")
            key = (_market_id(row.get("market_user_id")), row.get("mod_id"))
            if not key[0] or not isinstance(key[1], str) or not key[1] or key in seen:
                raise ValueError("Invalid or duplicate employee delivery identity")
            seen.add(key)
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
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    target_id = _market_id(market_user_id)
    target_name = str(username or "").strip()
    rows = _read_assignments(strict=strict)
    if not strict:
        rows = [row for row in rows if not row.get("reserved") or row.get("completed_versions")]
    if target_id <= 0 and not target_name:
        return rows
    if target_id <= 0:
        # Username-only lookup cannot prove the account owning an assignment.
        return []
    result: list[dict[str, Any]] = []
    for row in rows:
        row_id = _market_id(row.get("market_user_id"))
        if row_id == target_id:
            result.append(row)
    return result


def assigned_custom_mod_ids(
    market_user_id: int | None = None,
    username: str = "",
) -> set[str]:
    if _market_id(market_user_id) <= 0:
        return set()
    return {
        str(row.get("mod_id") or "").strip()
        for row in list_admin_employee_assignments(market_user_id, username)
        if str(row.get("mod_id") or "").strip()
    }


def installed_custom_employee_packs() -> list[dict[str, Any]]:
    from app.infrastructure.mods.employee_registry import get_employee_registry, _payload_files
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
        # Identity of the installed payload, not an archive/signature claim.
        # A fresh selection must be made if any installed bytes change.
        fingerprint = ""
        try:
            directory = registry._find_pack_dir(pack_id)
            path = Path(directory) if directory else None
            if path is not None and path.is_dir() and path.resolve() == path:
                files = _payload_files(path)
                if files is not None:
                    fingerprint = sha256(json.dumps(
                        sorted((str(name), digest) for name, digest in files.items()),
                        separators=(",", ":"), ensure_ascii=False,
                    ).encode()).hexdigest()
        except OSError:
            pass
        rows.append(
            {
                "payload_sha256": fingerprint,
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


class _TargetMappingRejected(LookupError):
    """Verified zero-side-effect identity rejection, before modifying sessions."""


def verified_market_user_id_for_username(username: str) -> int | None:
    """Resolve an already authenticated local username using the formal account mapping."""
    from app.db.models.user import User
    from app.enterprise.mod_entitlements import _session_row_db_context

    name = str(username or "").strip()
    if not name:
        return None
    with _session_row_db_context() as db:
        candidates = db.query(User).filter(User.username == name).all()
        if len(candidates) != 1:
            return None
        uid = _market_id(candidates[0].market_user_id)
        if not uid:
            return None
        matches = db.query(User).filter(User.market_user_id == uid).all()
        if len(matches) != 1 or matches[0].id != candidates[0].id:
            return None
        return uid


def _grant_local_sessions(mod_id: str, market_user_id: int, username: str) -> dict[str, Any]:
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.enterprise.mod_entitlements import _session_row_db_context

    target_name = str(username or "").strip()
    local_user_ids: list[int] = []
    local_usernames: list[str] = []
    updated_sessions = 0
    with _session_row_db_context() as db:
        candidates = db.query(User).filter(User.market_user_id == market_user_id).all()
        if len(candidates) != 1:
            raise _TargetMappingRejected("目标市场账号映射不存在或不唯一，停止发送")
        user = candidates[0]
        if target_name and str(user.username or "") != target_name:
            raise _TargetMappingRejected("目标市场账号与本机用户名不一致，停止发送")
        local_user_ids.append(int(user.id))
        local_usernames.append(str(user.username or ""))
        if local_user_ids:
            sessions = db.query(UserSession).filter(UserSession.user_id.in_(local_user_ids)).all()
            if any(_market_id(session.market_user_id) != market_user_id for session in sessions):
                raise _TargetMappingRejected("本机会话账号映射不一致，停止发送")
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
    expected_version: str = "",
    expected_payload_sha256: str = "",
) -> dict[str, Any]:
    mod = str(mod_id or "").strip()
    if not _MOD_ID_RE.fullmatch(mod):
        raise ValueError("定制员工 id 格式无效")
    if not expected_version or not re.fullmatch(r"[0-9a-f]{64}", expected_payload_sha256):
        raise ValueError("缺少明确确认的员工版本及内容指纹，请刷新后重新选择")
    from app.infrastructure.mods.employee_registry import get_employee_registry
    from app.infrastructure.mods.mod_manager import get_mod_manager

    registry = get_employee_registry(getattr(get_mod_manager(), "mods_root", ""))
    # Same lock as normal installation/uninstallation, held through grant.
    with registry._write_lock(mod):
        return _send_confirmed_employee(
            market_user_id, mod, username=username, note=note, sent_by=sent_by,
            expected_version=expected_version, expected_payload_sha256=expected_payload_sha256,
        )


def _send_confirmed_employee(
    market_user_id: int, mod_id: str, *, username: str, note: str, sent_by: str,
    expected_version: str, expected_payload_sha256: str,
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

    if (pack.get("version"), pack.get("payload_sha256")) != (expected_version, expected_payload_sha256):
        raise ValueError("员工版本或内容已变化，请刷新后重新确认")
    from app.mod_sdk.tenant_employee_packs import mark_tenant_owned_pack

    resolved_username = str(username or "").strip()
    sent_at = datetime.now(UTC).isoformat(timespec="seconds")
    clean_note = str(note or "").strip()[:500]
    node_id = _employee_node_id(pack, mod)
    attempt_id = uuid4().hex
    assignment = {
        "attempt_id": attempt_id,
        "reserved": True,
        "employee_id": node_id,
        "market_user_id": target_id,
        "username": resolved_username,
        "mod_id": mod,
        "name": str(pack.get("name") or mod),
        "version": str(pack.get("version") or ""),
        "payload_sha256": expected_payload_sha256,
        "sent_by": str(sent_by or "admin").strip()[:80] or "admin",
        "sent_at": sent_at,
        "note": clean_note,
    }
    if not assignment["version"]:
        raise ValueError("定制员工版本未知，请核实后处理")
    # Durable reservation before any grant. The complete operation is serialized
    # across processes; an abandoned reservation is never silently replayed.
    from filelock import FileLock

    ledger = _assignments_path()
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(ledger) + ".send.lock"):
        with _ASSIGNMENTS_LOCK:
            rows = _read_assignments(strict=True)
            previous = next((row for row in rows if _market_id(row.get("market_user_id")) == target_id
                             and row.get("mod_id") == mod), None)
            completed_versions = []
            if previous:
                proof = previous.get("completion")
                proven = (
                    isinstance(proof, dict) and proof.get("status") == "delivered"
                    and bool(proof.get("completed_at")) and bool(previous.get("attempt_id"))
                    and all(proof.get(k) == previous.get(k)
                            for k in ("attempt_id", "market_user_id", "mod_id", "employee_id", "version", "payload_sha256"))
                )
                if not proven or previous.get("employee_id") != node_id:
                    raise ValueError("该员工存在待核实发送记录，请通过正式交付工单处理")
                from app.application.private_mod_delivery_state import account_projects, account_scope

                project = account_projects(account_scope(target_id), [mod], strict=True)[0]
                node = (((project.get("tracks") or {}).get("employees") or {}).get("nodes") or {}).get(node_id) or {}
                if node.get("status") != "delivered":
                    raise ValueError("原交付节点尚未核实完成，请通过正式交付工单处理")
                completed_versions = list(previous.get("completed_versions") or [])
                completed_versions.append(previous["version"])
                if previous["version"] == assignment["version"]:
                    replay_username = resolved_username or str(previous.get("username") or "")
                    if verified_market_user_id_for_username(replay_username) != target_id:
                        raise _TargetMappingRejected("目标市场账号与本机用户名不一致，停止发送")
                    if previous.get("payload_sha256") != expected_payload_sha256:
                        raise ValueError("该版本已有不同或未知指纹的交付，请走正式交付工单核实")
                    return {
                        "delivered": True, "market_user_id": target_id, "mod_id": mod,
                        "name": previous.get("name"), "version": previous["version"],
                        "employee_id": node_id, "assignment": previous,
                        "track": {"scope": f"market:{target_id}", "node_id": node_id, "status": "delivered"},
                        "idempotent": True,
                    }
                if assignment["version"] in completed_versions:
                    raise ValueError("该版本已有完成记录，请核实后处理")
            assignment["completed_versions"] = sorted(set(completed_versions))
            rows = [row for row in rows if row is not previous]
            rows.append(assignment)
            _write_assignments(rows)
        try:
            grants = _grant_local_sessions(mod, target_id, username)
        except _TargetMappingRejected:
            # This exception is emitted only before modifying any session.
            # Restore the previous receipt (if any), while still holding the send lock.
            with _ASSIGNMENTS_LOCK:
                rows = _read_assignments(strict=True)
                if any(row.get("attempt_id") == attempt_id for row in rows):
                    rows = [row for row in rows if row.get("attempt_id") != attempt_id]
                    if previous is not None:
                        rows.append(previous)
                    _write_assignments(rows)
            raise
        if not grants["local_user_ids"]:
            raise LookupError("目标账号未在本机注册，无法直接发送定制员工")
        mark_tenant_owned_pack(mod)
        resolved_username = str(username or "").strip() or (
            grants["local_usernames"][0] if grants["local_usernames"] else ""
        )
        assignment["username"] = resolved_username

        delivery = _advance_employee_track(
            target_id,
            resolved_username,
            mod,
            pack,
            node_id,
            clean_note or "管理端直接发送定制员工",
        )
        # Record the outcome of THIS send, not a version inferred from mutable project state.
        # The original delivery path has now granted the target account, marked ownership,
        # and completed its employee node. A fresh direct send can confirm an upgrade even
        # when the older project node was already delivered.
        completed = (
            delivery.get("scope") == f"market:{target_id}"
            and delivery.get("node_id") == node_id
            and delivery.get("status") == "delivered"
            and bool(assignment["version"])
        )
        if completed:
            completion = {
                "attempt_id": attempt_id,
                "market_user_id": target_id,
                "mod_id": mod,
                "employee_id": node_id,
                "version": assignment["version"],
                "payload_sha256": expected_payload_sha256,
                "status": "delivered",
                "completed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            with _ASSIGNMENTS_LOCK:
                rows = _read_assignments(strict=True)
                for row in rows:
                    if row.get("attempt_id") == attempt_id:
                        row["completion"] = completion
                        row["username"] = resolved_username
                        row.pop("reserved", None)
                        _write_assignments(rows)
                        assignment["completion"] = completion
                        assignment.pop("reserved", None)
                        break

        return {
            "delivered": completed,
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
