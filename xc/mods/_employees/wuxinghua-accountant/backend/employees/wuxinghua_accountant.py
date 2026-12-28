"""五星花定制会计 direct_python 入口与宿主通用微信桥接口。

宿主通过 run_native_direct_chat_turn 以 importlib 按文件路径单独加载本文件（非包导入），
因此先自行把 ../vendor 注入 sys.path，再导入 wuxinghua_acct 内核。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_VENDOR = str(Path(__file__).resolve().parent.parent / "vendor")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)

from wuxinghua_acct import (  # noqa: E402
    __version__, billing, brain, discount_sheet, inbound_files, ingest, label_svc,
    materials_svc, outbox_svc, store, templates_svc,
)
from wuxinghua_acct.plib_common import export_price_summary  # noqa: E402


def _uid(payload: dict[str, Any] | None = None, ctx: dict[str, Any] | None = None) -> int:
    for src in (payload or {}, ctx or {}):
        v = src.get("user_id")
        if v is not None and str(v).strip() != "":
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    return 1


def _make_llm_adapter(ctx: dict[str, Any] | None):
    call_llm = (ctx or {}).get("call_llm")
    if not callable(call_llm):
        return None

    def _call(prompt: str) -> dict[str, Any]:
        return call_llm([{"role": "user", "content": prompt}], max_tokens=1500, temperature=0.1)

    return _call


def run(payload: dict[str, Any] | None = None, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    ctx = ctx if isinstance(ctx, dict) else {}
    uid = _uid(payload, ctx)
    op = str(payload.get("op") or ctx.get("action") or "chat").strip()

    if op == "chat":
        msg = str(
            payload.get("message")
            or payload.get("text")
            or payload.get("input")
            or payload.get("task")
            or payload.get("user_request")
            or ""
        ).strip()
        sess_in = payload.get("session") if isinstance(payload.get("session"), dict) and payload.get("stateless_session") else None
        r = brain.chat(
            uid,
            msg,
            source_dir=payload.get("source_dir"),
            llm_call=_make_llm_adapter(ctx),
            session_key=str(payload.get("session_key") or payload.get("conversation_id") or "default"),
            session_in=sess_in,
            files=payload.get("files"),
        )
        r["employee_id"] = "wuxinghua-accountant"
        r["version"] = __version__
        return r

    if op in ("make_labels", "labels"):
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        specs = payload.get("specs")
        if not specs and payload.get("message"):
            specs = label_svc.parse_labels_from_message(uid, base, str(payload["message"]), {})
        return label_svc.generate_labels(uid, base, list(specs or []), confirmed_print=bool(payload.get("confirm_print")), printer_name=payload.get("printer"))

    if op == "discount_summary":
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        return discount_sheet.generate_discount_summary(uid, base, entries=payload.get("entries") or [])

    if op == "material_summary":
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        if payload.get("supplier"):
            return materials_svc.query_supplier(base, uid, str(payload["supplier"]), month=payload.get("month"))
        return materials_svc.monthly_summary(uid, base, int(payload.get("month") or 12), int(payload.get("year") or 2026))

    if op == "wechat_files":
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        return inbound_files.handle_inbound_files(uid, base, payload.get("files") or [], str(payload.get("message") or ""))

    if op == "set_wechat_send_blocked":
        blocked = payload.get("blocked", True)
        if isinstance(blocked, str):
            blocked = blocked.strip().lower() not in ("false", "0", "no", "off")
        outbox_svc.set_send_blocked(uid, bool(blocked))
        return {
            "ok": True,
            "wechat_send_blocked": outbox_svc.is_send_blocked(uid),
            "reply": "微信发送功能已暂时封锁：仅读取微信文件并把产物放桌面。"
            if outbox_svc.is_send_blocked(uid)
            else "微信发送功能已临时解封（恢复 outbox 外发）。",
        }

    if op == "status":
        base = store.get_kv(user_id=uid, key="source_dir", default=brain.DEFAULT_SOURCE_DIR)
        conn = store.connect(uid)
        try:
            n_prod = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            n_ord = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            n_conf = conn.execute("SELECT COUNT(*) FROM orders WHERE status='confirmed'").fetchone()[0]
        finally:
            conn.close()
        tpl_reg = templates_svc.load_registry(uid)
        tpl_cnt = sum(1 for t in tpl_reg.get("templates", {}).values() if t.get("exists"))
        send_blocked = outbox_svc.is_send_blocked(uid)
        return {
            "ok": True,
            "reply": f"五星花定制会计 v{__version__} 运行中：源目录 {base}；产品价格观察 {n_prod:,} 条；送货单 {n_ord} 张（已确认入账 {n_conf} 张）；已验证模板 {tpl_cnt} 个；微信绑定 {store.get_kv(uid, 'wechat_bindings', []) or '（空）'}；微信发送：{'暂时封锁（仅读取微信文件，产物放桌面）' if send_blocked else '已开启'}。",
            "source_dir": base,
            "products_observations": n_prod,
            "orders_total": n_ord,
            "orders_confirmed": n_conf,
            "templates_verified": tpl_cnt,
            "wechat_bindings": store.get_kv(uid, "wechat_bindings", []) or [],
            "wechat_send_blocked": send_blocked,
            "version": __version__,
        }

    if op in ("configure", "import_sources"):
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        if op == "configure" and not payload.get("import_now"):
            store.set_kv(uid, "source_dir", base)
            return {"ok": True, "source_dir": base, "reply": f"已配置源目录：{base}"}
        rep = ingest.import_directory(uid, base, files=payload.get("files"))
        ts = templates_svc.scan_templates(uid, base)
        return {"ok": True, "reply": f"导入完成：{rep['files_ok']}/{rep['workbook_files_total']} 成功，价格观察 {rep['products_observations_total']:,} 条，模板 {ts['total_templates']} 个。", "report": rep, "templates": ts}

    if op == "create_delivery":
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        r = billing.create_delivery(
            uid, base, str(payload.get("unit") or payload.get("unit_query") or ""), payload.get("items") or [],
            order_no=payload.get("order_no"), order_date=payload.get("order_date"),
            confirm=bool(payload.get("confirm")), request_id=payload.get("request_id"),
            to_target=payload.get("to_target"), allow_draft_partial=bool(payload.get("allow_draft_partial", False)),
        )
        if r.get("ok") and not payload.get("confirm"):
            if r.get("items") and r.get("sheet_used"):
                txt, fls = brain._fmt_delivery_draft(r)
            else:
                txt = f"该 request_id 已处理过（幂等返回，未重复开单）：单号 {r.get('order_no')}，状态 {r.get('status')}，文件 {r.get('dn_file') or ''}"
                fls = [r["dn_file"]] if r.get("dn_file") and Path(str(r["dn_file"])).is_file() else []
            r["reply"] = txt
            r["files"] = fls
        return r

    if op == "confirm_delivery":
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        r = billing.confirm_order(uid, base, str(payload.get("unit") or ""), payload.get("order_no"))
        r.setdefault("reply", f"确认结果：{r.get('order_no')} -> {r.get('ledger') or r.get('error')}")
        return r

    if op == "record_payment":
        r = billing.record_payment(uid, str(payload.get("unit") or ""), float(payload.get("amount") or 0), payload.get("pay_date"), str(payload.get("method") or "微信/银行"), str(payload.get("note") or ""))
        r["reply"] = f"已登记收款 {store.fmt_money(r.get('amount'))} 元（{r.get('unit')}），登记表 {r.get('register_file')}" if r.get("ok") else str(r.get("error"))
        return r

    if op == "make_statement":
        base = str(payload.get("source_dir") or store.get_kv(uid, "source_dir", brain.DEFAULT_SOURCE_DIR))
        r = billing.make_statement(uid, base, str(payload.get("unit") or ""), payload.get("period_end"), payload.get("opening_balance"), str(payload.get("opening_note") or ""))
        r["reply"] = (
            f"已对 {r['unit']} 出对账单（截止 {r['period_end']}）：期末 {store.fmt_money(r['closing_balance'])} 元（{r['closing_rmb_upper']}）。Word：{r['docx_file']}；Excel：{r['xlsx_file']}"
            if r.get("ok") else str(r.get("error"))
        )
        if r.get("ok"):
            r["files"] = [r["docx_file"], r["xlsx_file"]]
        return r

    if op == "lookup_price":
        lk = ingest.lookup_price(uid, str(payload.get("unit") or ""), str(payload.get("model") or ""), str(payload.get("name") or ""), payload.get("spec"))
        lk["reply"] = f"查到单价 {lk['record']['price']} 元（{lk['record']['basis']}）" if lk.get("found") else lk.get("message")
        return lk

    if op == "scan_templates":
        return templates_svc.scan_templates(uid, payload.get("source_dir"))
    if op == "export_price_summary":
        p = export_price_summary(uid)
        return {"ok": True, "file": p, "files": [p], "reply": f"已导出多客户产品价格汇总：{p}"}
    if op == "set_wechat_targets":
        targets = [str(t).strip() for t in (payload.get("targets") or payload.get("bindings") or []) if str(t).strip()]
        store.set_kv(uid, "wechat_bindings", targets)
        return {"ok": True, "wechat_bindings": targets, "reply": f"微信绑定名单已更新为：{targets or '（空）'}"}
    if op == "outbox_enqueue":
        return outbox_svc.enqueue(uid, str(payload.get("target") or ""), str(payload.get("text") or ""), payload.get("files"), source="wuxinghua_api")
    if op == "outbox_status":
        return outbox_svc.outbox_status(uid)
    if op == "retry_failed":
        return outbox_svc.retry_failed(uid, payload.get("item_ids"))
    if op == "outbox_claim":
        return {"item": outbox_svc.outbox_claim(uid)}
    if op == "outbox_ack":
        return outbox_svc.outbox_ack(uid, str(payload.get("id") or ""), bool(payload.get("ok")), str(payload.get("detail") or ""), str(payload.get("error") or ""))
    return {"ok": False, "reply": f"未知操作 op={op}，可用 op：chat/status/configure/import_sources/create_delivery/confirm_delivery/record_payment/make_statement/lookup_price/scan_templates/export_price_summary/set_wechat_targets/outbox_enqueue/outbox_status/outbox_claim/outbox_ack"}


# ---------------------------------------------------------------------------
# 宿主通用 wechat_bridge 协议（在 manifest actions.direct_python.wechat_bridge=true 声明后由宿主发现调用）
# ---------------------------------------------------------------------------


def route_contact(user_id: int, contact: str) -> bool:
    """仅对显式配置到本 Mod 微信名单里的联系人接管，默认名单为空，绝不与校园/客服抢消息。"""
    c = str(contact or "").strip()
    if not c:
        return False
    bindings = store.get_kv(user_id, "wechat_bindings", []) or []
    return c in [str(b).strip() for b in bindings]


async def handle_wechat(
    user_id: int,
    contact: str,
    message: str,
    history: list[Any] | None = None,
    llm_caller: Any = None,
    files: Any = None,
) -> dict[str, Any]:
    """微信只读接待：发送功能暂时封锁，仅读取发来的文件在本机处理并把草稿/产物放桌面，不回复也不入外发队列。"""
    msg = str(message or "").strip()
    base = str(store.get_kv(user_id=user_id, key="source_dir", default=brain.DEFAULT_SOURCE_DIR) or brain.DEFAULT_SOURCE_DIR)
    desktop_files: list[str] = []

    def _collect_desktop(paths: list[Any]) -> None:
        for f in paths or []:
            p = Path(str(f))
            if not p.is_file():
                continue
            try:
                desk = str(store.copy_to_desktop(p))
            except OSError:
                continue
            if desk not in desktop_files:
                desktop_files.append(desk)

    if files:
        fr = inbound_files.handle_inbound_files(user_id, base, files, msg, from_wechat=True)
        reply = str(fr.get("reply") or "已收到文件。").strip()
        _collect_desktop(fr.get("desktop_files") or [])
        _collect_desktop(fr.get("files") or [])
        receipt = store.append_desktop_receipt(
            user_id,
            f"微信文件来自「{contact}」",
            reply + ("\n桌面产物：\n" + "\n".join(desktop_files) if desktop_files else ""),
        )
        desktop_files.append(str(receipt))
        return {
            "ok": True, "queued": False, "handled": True, "silent": True, "action": "desktop_only",
            "reply": reply, "intent": "wechat_inbound_file", "desktop_files": desktop_files,
            "reason": "微信发送已封锁：已读取文件并把草稿/产物放桌面",
        }

    # 文字消息也只在本地确定性处理（不调用 LLM、不回复微信），产物复制到桌面并写回执
    r = brain.chat(user_id, msg, session_key=f"wechat:{contact}")
    reply = str(r.get("reply") or "").strip()
    out_files = [f for f in (r.get("files") or []) if Path(str(f)).is_file()]
    if str(r.get("intent") or "").startswith("inbound_confirm"):
        for f in out_files:
            cand = store.desktop_output_dir() / f"已入账_{Path(str(f)).name}"
            if cand.is_file() and str(cand) not in desktop_files:
                desktop_files.append(str(cand))
    else:
        _collect_desktop(out_files)
    if reply or desktop_files:
        receipt = store.append_desktop_receipt(
            user_id,
            f"微信消息来自「{contact}」：{msg[:120]}",
            reply + ("\n桌面产物：\n" + "\n".join(desktop_files) if desktop_files else ""),
        )
        desktop_files.append(str(receipt))
    return {
        "ok": True, "queued": False, "handled": True, "silent": True, "action": "desktop_only",
        "reply": reply, "intent": r.get("intent") or "wechat_silent", "files": out_files,
        "desktop_files": desktop_files,
        "reason": "微信发送已封锁：本机已处理，未回复微信",
    }


def outbox_claim(user_id: int) -> dict | None:
    return outbox_svc.outbox_claim(user_id)


def outbox_ack(user_id: int, item_id: str, ok: bool, detail: str = "", error: str = "") -> dict[str, Any]:
    return outbox_svc.outbox_ack(user_id, item_id, ok, detail, error)


def outbox_owns(user_id: int, item_id: str) -> bool:
    return outbox_svc.outbox_owns(user_id, item_id)


def queue_message(user_id: int, target: str, text: str, files: list[str] | None = None) -> dict[str, Any]:
    if isinstance(user_id, dict):
        return run({**user_id, "op": "outbox_enqueue"})
    return outbox_svc.enqueue(user_id, target, text, files, source="wuxinghua_direct")


def _wrap_op(op_name: str):
    def _fn(payload: dict[str, Any] | None = None, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        p = dict(payload) if isinstance(payload, dict) else {}
        p["op"] = op_name
        return run(p, ctx)

    _fn.__name__ = op_name
    return _fn


status = _wrap_op("status")
handle_message = _wrap_op("chat")
import_sources = _wrap_op("import_sources")
create_delivery = _wrap_op("create_delivery")
confirm_delivery = _wrap_op("confirm_delivery")
record_payment = _wrap_op("record_payment")
make_statement = _wrap_op("make_statement")
lookup_price = _wrap_op("lookup_price")


def retry_failed(payload: dict[str, Any] | None = None, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    p = dict(payload) if isinstance(payload, dict) else {}
    return outbox_svc.retry_failed(_uid(p, ctx), p.get("item_ids"))
