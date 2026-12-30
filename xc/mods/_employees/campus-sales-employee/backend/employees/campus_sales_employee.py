"""校园业务员员工包 direct_python 入口（run(payload, ctx)）及宿主接待胶水调用接口。"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

_PACK_ROOT = Path(__file__).resolve().parents[2]
_VENDOR = _PACK_ROOT / "backend" / "vendor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

from campus_sales import brain, store

EMPLOYEE_ID = "campus-sales-employee"


def route_role(user_id: int, contact: str) -> str | None:
    return store.role_for_contact(int(user_id or 0), contact)


def has_pending_xiaox_report(user_id: int, tenant: str, report_id: str) -> bool:
    return bool(tenant and report_id and user_id > 0) and any(
        item.get("id") == report_id and item.get("status") == "awaiting_xiaox"
        and item.get("xiaox_report_scope") == {"tenant": tenant, "owner": str(user_id)}
        for item in store.load(user_id).get("outbox") or []
    )


def status_snapshot(user_id: int) -> dict[str, Any]:
    return store.status_snapshot(int(user_id or 0))


def recover_outbox(user_id: int) -> None:
    """回收超时 sending 与已证实未发出的失败项（有次数和冷却上限，防止死循环或重复外发）。"""
    uid = int(user_id or 0)

    def _do(st: dict[str, Any]) -> None:
        now = time.time()
        for it in st.get("outbox") or []:
            if it.get("target") == store.MOMENT_TARGET:
                continue
            stt = str(it.get("status") or "")
            age = now - float(it.get("created_at") or now)
            att = int(it.get("attempts") or 0)
            upd = float(it.get("updated_at") or 0)
            if stt == "sending" and now - upd > 150:
                if age <= 3600 and att < 3:
                    it.update(status="pending", next_try=0.0)
                else:
                    it.update(status="failed", done_at=now, next_try=0.0, error="超时未确认，已停自动重发")
            elif stt == "failed" and "未发出" in str(it.get("error") or "") and att < 3 and age <= 3600 and now - upd > 20 and float(it.get("next_try") or 0) <= now:
                it.update(status="pending", next_try=0.0)

    store.update(uid, _do)


def outbox_claim(user_id: int) -> dict[str, Any] | None:
    recover_outbox(int(user_id or 0))
    return store.claim_outbox(int(user_id or 0))


def outbox_ack(user_id: int, item_id: str, ok: bool, detail: str = "", error: str = "") -> dict[str, Any]:
    return store.ack_outbox(int(user_id or 0), str(item_id or ""), bool(ok), str(detail or ""), str(error or ""))


def queue_message(user_id: int, target: str, text: str = "", file_keys: list[str] | None = None, files: list[str] | None = None) -> dict[str, Any]:
    paths: list[str] = []
    if file_keys:
        paths.extend(store.resolve_file_keys(int(user_id), file_keys))
    for f in files or []:
        # 手工管理端调用允许传交付目录内已存在的具体文件路径（仍做范围校验）
        st_dir = Path(str(store.load(int(user_id))["config"]["deliverables_dir"])).resolve()
        p = Path(str(f)).expanduser().resolve()
        if p.is_file() and (p.is_relative_to(st_dir) or str(p) in [v["path"] for v in store.file_catalog(user_id).values()]):
            paths.append(str(p))
    paths = list(dict.fromkeys(paths))
    return store.enqueue_outbox(int(user_id or 0), str(target or "").strip(), str(text or ""), paths, source="manual_api")


def queue_moment(
    user_id: int, text: str = "", image_paths: list[str] | None = None,
    visibility: str = "public", file_keys: list[str] | None = None,
) -> dict[str, Any]:
    return store.enqueue_moment(int(user_id or 0), str(text or ""), image_paths, str(visibility or "public"), file_keys)


def moment_status(user_id: int, item_id: str = "") -> dict[str, Any]:
    return store.moment_status(int(user_id or 0), str(item_id or ""))


async def handle_wechat_turn(
    user_id: int,
    contact: str,
    role: str,
    message: str,
    screen_history: list[dict[str, Any]] | None,
    llm: brain.LlmFn,
    is_group: bool = False,
) -> dict[str, Any]:
    return await brain.handle_wechat_turn(user_id, contact, role, message, screen_history, llm, is_group=is_group)


async def chat_reply(user_id: int, message: str, llm: brain.LlmFn) -> dict[str, Any]:
    return await brain.chat_reply(user_id, message, llm)


async def proactive_tick(user_id: int, llm: brain.LlmFn, force: bool = False) -> dict[str, Any]:
    return await brain.proactive_tick(user_id, llm, force=force)


def status_text(user_id: int) -> str:
    s = status_snapshot(user_id)
    files = [f["label"] for f in s["deliverables"]["files"]]
    oc = s["outbox_counts"]
    return (
        f"我是校园业务员。当前单：{s['topic']}（附录A第01题）。"
        f"封面待补：{'、'.join(s['missing_cover']) or '无'}。"
        f"已生成可交付文件：{'、'.join(files) if files else '尚未生成'}。"
        f"微信外发队列：待发{oc['pending']}、发送中{oc['sending']}、已确认发出{oc['sent']}、失败{oc['failed']}；待小X汇报{oc.get('awaiting_xiaox', 0)}、已交小X{oc.get('xiaox_received', 0)}。"
        f"交付目录：{s['deliverables_dir']}"
    )


def run_deliverables(user_id: int, to_client: bool = True, background: bool = True, redeliver_cover: bool = False) -> dict[str, Any]:
    return brain.kick_generate(int(user_id or 0), to_client=to_client, to_boss=True, redeliver_cover=redeliver_cover, background=background)


def retry_failed(user_id: int, item_ids: list[str] | None = None) -> dict[str, Any]:
    return store.retry_failed(int(user_id or 0), item_ids)


def update_flags(user_id: int, flags: dict[str, Any]) -> dict[str, Any]:
    clean = {k: bool(flags[k]) for k in ("auto_reply_enabled", "proactive_enabled") if k in flags}

    def _u(st: dict[str, Any]) -> dict[str, Any]:
        st["config"].update(clean)
        return st["config"]

    store.update(int(user_id or 0), _u)
    return status_snapshot(int(user_id or 0))


def run(payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    """宿主员工运行时入口：支持 status / queue_message / run_deliverables / retry_failed / handle_message / proactive_tick。"""
    import asyncio

    payload = payload if isinstance(payload, dict) else {}
    ctx = ctx or {}
    user_id = int(payload.get("user_id") or ctx.get("user_id") or 0)
    op = str(payload.get("op") or payload.get("mode") or ("handle_message" if payload.get("message") else "status")).strip()
    parent_owner = ctx.get("campus_parent_receipt_owner")
    parent_receipt = type(parent_owner) is int and parent_owner > 0
    if parent_receipt:
        if payload.get("user_id") not in (None, parent_owner, str(parent_owner)):
            return {"ok": False, "error": "父任务员工所有者不匹配"}
        user_id = parent_owner
        if op not in ("status", "chat", "run_deliverables", "ack_xiaox_report"):
            return {"ok": False, "error": "父任务须由小X统一回报，员工不得直接外发"}


    def _retain_parent_report(text: str, files: list[str] | None = None) -> dict[str, Any]:
        scope = ctx.get("campus_parent_scope")
        if not parent_receipt or not isinstance(scope, dict):
            return {"ok": False, "error": "缺少已核验原父任务范围"}
        boss = str(store.load(user_id)["config"]["boss_contact"]).strip()
        return store.enqueue_outbox(user_id, boss, text, files, source="xiaox_parent_result", verified_report_scope=scope)

    def _llm_from_ctx() -> brain.LlmFn | None:
        call_llm = ctx.get("call_llm")
        if not callable(call_llm):
            return None

        async def _invoke(sys_prompt: str, user_prompt: str) -> str:
            res = call_llm(
                [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
                max_tokens=1500,
                temperature=0.4,
            )
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, dict):
                return str(res.get("content") or res.get("text") or res.get("message") or "")
            return str(res or "")

        return _invoke

    async def _go() -> dict[str, Any]:
        if op == "ack_xiaox_report":
            if not parent_receipt or not isinstance(ctx.get("campus_parent_scope"), dict):
                return {"ok": False, "error": "报告回执需要小X可信父任务"}
            return store.acknowledge_xiaox_report(user_id, ctx["campus_parent_scope"], str(payload.get("report_id") or ""))
        if op == "status":
            result = {"ok": True, "handler": "direct_python", "output": status_text(user_id), "data": status_snapshot(user_id)}
            if parent_receipt:
                result["pending_xiaox_reports"] = store.pending_xiaox_reports(user_id, ctx.get("campus_parent_scope") or {}, str(payload.get("report_cursor") or ""))
            return result
        if op == "queue_message":
            out = queue_message(
                user_id,
                str(payload.get("target") or ""),
                str(payload.get("text") or ""),
                payload.get("file_keys") if isinstance(payload.get("file_keys"), list) else None,
                payload.get("files") if isinstance(payload.get("files"), list) else None,
            )
            return {"ok": bool(out.get("ok")), "handler": "direct_python", "output": out}
        if op == "queue_moment":
            out = queue_moment(
                user_id,
                str(payload.get("text") or ""),
                payload.get("images") if isinstance(payload.get("images"), list) else None,
                str(payload.get("visibility") or "public"),
                payload.get("file_keys") if isinstance(payload.get("file_keys"), list) else None,
            )
            return {"ok": bool(out.get("ok")), "handler": "direct_python", "output": out}
        if op == "retry_failed":
            return {"ok": True, "output": store.retry_failed(user_id, payload.get("item_ids"))}
        if op == "run_deliverables":
            if parent_receipt:
                res = brain.generate_parent_receipt(user_id, to_client=bool(payload.get("to_client", True)))
                report = _retain_parent_report("校园资料生成成功，详见本次员工任务回执。" if res.get("ok") else "校园资料生成或入队未成功，详见员工回执。")
                return {"ok": bool(res.get("ok")), "output": res, "status": status_snapshot(user_id), "xiaox_report": report}
            res = brain.kick_generate(
                user_id,
                to_client=bool(payload.get("to_client", True)),
                to_boss=True,
                redeliver_cover=bool(payload.get("redeliver_cover")),
                background=bool(payload.get("background", False)),
            )
            return {"ok": bool(res.get("ok")), "output": res, "status": status_snapshot(user_id)}
        llm = _llm_from_ctx()
        if op == "chat":
            if llm is None:
                return {"ok": False, "error": "员工运行时未提供 call_llm", "handler": "direct_python"}
            text = str(payload.get("message") or payload.get("user_request") or payload.get("task") or "").strip()
            if not text:
                return {"ok": True, "handler": "direct_python", "output": status_text(user_id)}
            out = await brain.chat_reply(user_id, text, llm, parent_receipt=True) if parent_receipt else await chat_reply(user_id, text, llm)
            result = {"ok": bool(out.get("ok", True)), "handler": "direct_python", "output": out.get("reply") or "", "reply": out.get("reply") or "", "data": out}
            if parent_receipt:
                result["xiaox_report"] = _retain_parent_report(str(out.get("reply") or "校园员工已返回任务回执。"), out.get("files") or [])
            return result
        if op == "handle_message" and str(payload.get("message") or "").strip():
            contact = str(payload.get("contact") or payload.get("target") or store.load(user_id)["config"]["client_contact"])
            role = store.role_for_contact(user_id, contact) or str(payload.get("role") or "client")
            if llm is None:
                return {"ok": False, "error": "员工运行时未提供 call_llm"}
            out = await handle_wechat_turn(user_id, contact, role, str(payload.get("message")), payload.get("history") or [], llm)
            return {"ok": True, "output": out, "reply": str(out.get("reply") or ""), "status": status_snapshot(user_id)}
        if op == "proactive_tick":
            if llm is None:
                return {"ok": False, "error": "员工运行时未提供 call_llm"}
            out = await proactive_tick(user_id, llm, force=bool(payload.get("force")))
            return {"ok": bool(out.get("ok", True)), "output": out}
        return {"ok": False, "error": f"未知操作 op={op}"}

    return _run_coro_sync(_go())


def _run_coro_sync(coro: Any) -> Any:
    """宿主 execute_employee_task_local 在同步线程里调用 run；若已在运行中的事件循环内，换独立线程跑独立循环。"""
    import asyncio
    import threading

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        return asyncio.run(coro)

    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["val"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc

    t = threading.Thread(target=_target)
    t.start()
    t.join(timeout=900)
    if "err" in box:
        raise box["err"]
    return box.get("val", {"ok": False, "error": "执行超时"})
