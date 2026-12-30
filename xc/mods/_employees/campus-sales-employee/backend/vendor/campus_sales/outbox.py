"""Campus outbox and XiaoX receipt routing; original per-owner storage remains in store."""
from __future__ import annotations

import copy
import time
import uuid
from pathlib import Path
from typing import Any


def _boss_wechat_target(config: dict[str, Any], target: Any) -> bool:
    """This is an output routing preference, never sender authentication."""
    normalized = str(target or "").strip()
    aliases = {str(value or "").strip() for value in (config.get("boss_aliases") or [])}
    aliases.add(str(config.get("boss_contact") or "").strip())
    return bool(normalized and normalized in aliases)


def pending_xiaox_reports(user_id: int, scope: dict[str, str], after: str = "") -> dict[str, Any]:
    """Page and mark receipt reads under a host-verified same-owner parent scope.
    Legacy reports without a trustworthy tenant remain preserved, not adopted.
    """
    from . import store

    tenant, owner, parent = (str(scope.get(k) or "") for k in ("tenant", "owner", "parent_run"))
    if not tenant or owner != str(user_id) or not parent:
        return {"ok": False, "error": "小X父任务报告范围未绑定"}

    def _do(st: dict[str, Any]) -> dict[str, Any]:
        pending = [it for it in st.get("outbox") or [] if it.get("status") == "awaiting_xiaox"]
        scoped = [it for it in pending if it.get("xiaox_report_scope") == {"tenant": tenant, "owner": owner}]
        scoped.sort(key=lambda it: str(it["id"]))
        page = [it for it in scoped if str(it["id"]) > after][:20]
        for it in page:
            it["xiaox_read_parent"] = parent
        return {"ok": True, "items": copy.deepcopy(page), "next_cursor": str(page[-1]["id"]) if page else "",
                "remaining": len(scoped), "unbound_count": sum(not it.get("xiaox_report_scope") for it in pending)}

    return store.update(user_id, _do)


def acknowledge_xiaox_report(user_id: int, scope: dict[str, str], report_id: str) -> dict[str, Any]:
    """Acknowledges parent receipt only; never reflects or triggers WeChat sending."""
    from . import store

    tenant, owner, parent = (str(scope.get(k) or "") for k in ("tenant", "owner", "parent_run"))
    if not tenant or owner != str(user_id) or not parent:
        return {"ok": False, "error": "小X父任务报告范围未绑定"}

    def _do(st: dict[str, Any]) -> dict[str, Any]:
        for it in st.get("outbox") or []:
            if it.get("id") != report_id or it.get("xiaox_report_scope") != {"tenant": tenant, "owner": owner}:
                continue
            if it.get("status") == "xiaox_received" and it.get("xiaox_received_parent") == parent:
                return {"ok": True, "status": "xiaox_received", "already": True}
            if it.get("status") != "awaiting_xiaox" or it.get("xiaox_read_parent") != parent:
                break
            it.update(status="xiaox_received", xiaox_received_parent=parent, updated_at=time.time())
            return {"ok": True, "status": "xiaox_received", "already": False}
        return {"ok": False, "error": "未读取或报告范围不匹配"}

    return store.update(user_id, _do)


def enqueue_outbox(
    user_id: int, target: str, text: str = "", files: list[str] | None = None,
    source: str = "manual", kind: str = "chat", visibility: str = "", *, require_client: bool = False, verified_report_scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    from . import store

    uid = int(user_id or 0)
    target = str(target or "").strip()
    kind = "moment" if kind == "moment" else "chat"
    vis = str(visibility or "public") if kind == "moment" else ""
    if kind == "moment" and vis not in ("private", "public"):
        return {"ok": False, "error": "visibility 仅支持 private（仅自己可见）或 public（公开）"}
    text = store.clean_outbound_text(str(text or ""))
    if text and not store.is_safe_outbound_text(text):
        return {"ok": False, "rejected": True, "error": "外发文本含工具标签/本机路径/原始JSON，已安全拦截不发送"}
    paths: list[str] = []
    for f in files or []:
        fp = Path(str(f)).expanduser()
        if fp.is_file() and fp.stat().st_size > 0 and fp.stat().st_size < 100 * 1024 * 1024:
            paths.append(str(fp.resolve()))
    if not text and not paths:
        return {"ok": False, "error": "空消息且无附件，未入队"}

    def _do(st: dict[str, Any]) -> dict[str, Any]:
        cfg = st["config"]
        legal = {str(cfg.get("client_contact") or "").strip(), str(cfg.get("boss_contact") or "").strip()} - {""}
        if kind != "moment" and target not in legal:
            return {"ok": False, "error": f"目标「{target}」不在允许外发联系人内（仅 {sorted(legal)}）"}
        now = time.time()
        outbox = st.get("outbox") or []
        for pending in outbox:
            if pending.get("status") == "pending" and pending.get("kind") != "moment" and _boss_wechat_target(cfg, pending.get("target")):
                pending.update(status="awaiting_xiaox", updated_at=now)
        boss_report = kind != "moment" and _boss_wechat_target(cfg, target)
        if require_client and (kind == "moment" or boss_report or target != str(cfg.get("client_contact") or "").strip()):
            return {"ok": False, "status": "rejected", "error": "当前客户目标已变化或与老板冲突，未入队"}
        status = "awaiting_xiaox" if boss_report else "pending"
        report_scope = None
        if verified_report_scope is not None:
            if not boss_report or str(verified_report_scope.get("owner") or "") != str(uid) or not all(verified_report_scope.get(k) for k in ("tenant", "parent_run", "child_run")):
                return {"ok": False, "status": "rejected", "error": "报告归属或老板目标不匹配"}
            report_scope = {k: verified_report_scope[k] for k in ("tenant", "owner")}
        nt = store._norm_text(text)
        for it in outbox:
            if it.get("target") != target or it.get("xiaox_report_scope") != report_scope:
                continue
            if report_scope is not None and it.get("xiaox_origin_child") != verified_report_scope["child_run"]:
                continue
            if it.get("status") in ("pending", "sending", "awaiting_xiaox", "xiaox_received") and store._norm_text(it.get("text")) == nt and (it.get("files") or []) == paths:
                if boss_report and it.get("status") == "pending":
                    it.update(status="awaiting_xiaox", updated_at=now)
                return {"ok": True, "id": it["id"], "deduped": True, "status": it["status"]}
            if it.get("status") == "sent" and now - float(it.get("done_at") or 0) < 900 and nt and store._norm_text(it.get("text")) == nt and (it.get("files") or []) == paths:
                return {"ok": True, "id": it["id"], "deduped": True, "status": "sent"}
        item = {
            "id": uuid.uuid4().hex[:16],
            "kind": kind,
            "visibility": vis,
            "target": target,
            "text": text,
            "files": paths,
            "source": source,
            "status": status,
            "attempts": 0,
            "created_at": now,
            "updated_at": now,
            "done_at": 0.0,
            "error": "",
            "detail": "",
        }
        if report_scope is not None:
            item.update(xiaox_report_scope=report_scope, xiaox_origin_parent=verified_report_scope["parent_run"],
                        xiaox_origin_child=verified_report_scope["child_run"])
        outbox.append(item)
        # The old ring must not discard outstanding XiaoX reports.
        retained = {entry["id"] for entry in outbox[-300:]}
        st["outbox"] = [entry for entry in outbox if entry["id"] in retained or entry.get("status") in ("awaiting_xiaox", "sending", "held_target_changed", "xiaox_received")]
        return {"ok": True, "id": item["id"], "deduped": False, "status": status}

    return store.update(uid, _do)


def claim_outbox(user_id: int) -> dict[str, Any] | None:
    from . import store

    uid = int(user_id or 0)

    def _do(st: dict[str, Any]) -> dict[str, Any] | None:
        now = time.time()
        for it in st.get("outbox") or []:
            if it.get("status") != "pending" or it.get("kind") == "moment":
                continue
            target = str(it.get("target") or "").strip()
            if _boss_wechat_target(st["config"], target):
                it.update(status="awaiting_xiaox", updated_at=now)
            elif target != str(st["config"].get("client_contact") or "").strip():
                it.update(status="held_target_changed", updated_at=now)
        todo = [it for it in st.get("outbox") or [] if it.get("status") == "pending" and float(it.get("next_try") or 0) <= now]
        if todo:
            it = sorted(todo, key=lambda x: float(x.get("created_at") or 0))[0]
            it["status"] = "sending"
            it["attempts"] = int(it.get("attempts") or 0) + 1
            it["updated_at"] = now
            return copy.deepcopy(it)
        return None

    return store.update(uid, _do)
