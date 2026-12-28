"""五星花定制会计统一对话大脑：确定性业务路由 + 多轮会话持久化 + 可选 LLM 辅助理解与通用问答。"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Callable

from . import billing, ingest, outbox_svc, profiles, qa_multi_doc, qa_product_lib, qa_sales_shipment, qa_statements, reconcile, store, templates_svc
from .plib_common import ensure_imported, export_price_summary

DEFAULT_SOURCE_DIR = "/Users/a4243342/Desktop/2026.10月综合系列"

SYS_FALLBACK = (
    "你是「五星花定制会计」，基于 XC 智能会计专业底座为成都国圣工业（五星花）定制的专职会计。"
    "你只回答会计、开单、对账、出货、材料、应收应付、单据模板与产品库相关问题。"
    "铁律：金额不能口算编造；不确定的单价/余额/客户数据明确说需要先查表或导入，绝不虚构；"
    "说明你能做的具体动作：查历史价、开送货单（先草稿，确认后写台账副本，不动桌面原件）、生成客户对账单、"
    "登记收款、核对出货/退货/材料/销售汇总、导入16客户产品库（报价优先成交兜底）、按模板库出单据或标通用草稿、"
    "微信收发指令与文件（默认不绑任何联系人，显式绑定后才收发）。"
)


def _resolve_source_dir(user_id: int, source_dir: str | None) -> str:
    cand = source_dir or store.get_kv(user_id, "source_dir", "") or DEFAULT_SOURCE_DIR
    if cand and Path(cand).is_dir():
        return cand
    if Path(DEFAULT_SOURCE_DIR).is_dir():
        return DEFAULT_SOURCE_DIR
    return source_dir or ""


def _load_sess(user_id: int, key: str) -> dict[str, Any]:
    return store.get_kv(user_id, f"sess:{key}", {}) or {}


def _save_sess(user_id: int, key: str, sess: dict[str, Any]) -> None:
    sess["history"] = (sess.get("history") or [])[-10:]
    store.set_kv(user_id, f"sess:{key}", sess)


def _known_unit_names(source_dir: str) -> list[str]:
    names: list[str] = []
    sd = Path(source_dir) / "26年出货单打印"
    if sd.is_dir():
        for p in sorted(sd.glob("*.xlsx")):
            if p.name.startswith("~$"):
                continue
            st = p.stem.replace("、", "")
            names.append(st)
            for suf in ("电视柜", "家私", "李总", "杨总", "张总"):
                if st.endswith(suf) and len(st) > len(suf):
                    names.append(st[: -len(suf)])
    for extra in ("名品", "晶美鑫", "七彩", "七彩乐园", "新旺", "博旺", "新旺博旺", "澜宇"):
        names.append(extra)
    # longest first so 澜宇电视柜 matches before 澜宇
    return sorted({n for n in names if len(n) >= 2}, key=len, reverse=True)


def _detect_unit_query(source_dir: str, msg: str, sess: dict[str, Any] | None = None, allow_last: bool = False) -> str:
    am = profiles.match_alias_in_text(0, msg)
    if am:
        return am["query"]
    for n in _known_unit_names(source_dir):
        if n in msg:
            if n in ("新旺", "博旺"):
                return "新旺博旺"
            if n == "七彩":
                return "七彩乐园"
            return n
    if allow_last and sess:
        return sess.get("last_unit") or sess.get("last_draft_unit") or ""
    return ""


def _parse_date_cn(msg: str, default_year: int = 2026) -> str:
    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", msg)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月(底|末)?", msg)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        day = calendar.monthrange(y, mo)[1]
        return f"{y:04d}-{mo:02d}-{day:02d}"
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", msg)
    if m:
        return f"{default_year:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    if "9 月底" in msg or "9月底" in msg:
        return f"{default_year}-09-30"
    return ""


def _parse_period_end(msg: str) -> str:
    d = _parse_date_cn(msg)
    if d:
        return d
    compact = msg.replace(" ", "")
    m = re.search(r"(\d{1,2})[—\-~至](\d{1,2})月", compact)
    if m:
        y = 2026
        ym = re.search(r"(20\d{2})年", compact)
        if ym:
            y = int(ym.group(1))
        mo = int(m.group(2))
        return f"{y:04d}-{mo:02d}-{calendar.monthrange(y, mo)[1]:02d}"
    m = re.search(r"(\d{1,2})月", compact)
    if m and ("对账单" in compact or "截止" in compact or "截至" in compact):
        y = int(re.search(r"(20\d{2})年", compact).group(1)) if re.search(r"(20\d{2})年", compact) else 2026
        mo = int(m.group(1))
        return f"{y:04d}-{mo:02d}-{calendar.monthrange(y, mo)[1]:02d}"
    return ""


from .order_parse import _parse_items_llm, _parse_items_regex  # noqa: E402


def _fmt_delivery_draft(res: dict[str, Any], extra_note: str = "") -> tuple[str, list[str]]:
    lines = [
        f"已按「{res['unit']}」原版式送货单模板（工作表「{res['sheet_used']}」）生成送货单草稿，单号 **{res['order_no']}**，日期 {res['order_date']}（当前状态：草稿，**尚未写入台账**，桌面原始文件未改动）：",
    ]
    meta_parts = []
    if res.get("buyer"):
        meta_parts.append(f"抬头购货单位：{res['buyer']}")
    if res.get("contact_person"):
        meta_parts.append(f"联系人：{res['contact_person']}")
    if meta_parts:
        lines.append("｜".join(meta_parts))
    for i, it in enumerate(res.get("items", []), 1):
        un = it.get("unit_name") or "件"
        u_txt = f"{it['qty']:g} {un}" if un == "桶" else f"{it['qty']:g} 件"
        spec_src = f"；规格：{it['spec_source']}" if it.get("spec_source") else ""
        lines.append(
            f"{i}. 型号 {it['model'] or '（无）'}｜{it['name']}｜{u_txt} × {it['spec']:g} = {store.fmt_money(it['kg'])} KG｜"
            f"单价 {store.fmt_money(it['price'])} 元（{it['price_source']}{('：' + it['price_ref']) if it['price_ref'] else ''}{spec_src}）｜金额 {store.fmt_money(it['amount'])} 元"
        )
    all_bucket = all((it.get("unit_name") or "件") == "桶" for it in res.get("items", []))
    tot_u = "桶" if all_bucket else "件"
    lines.append(f"合计：{res['total_qty']:g} {tot_u}、{store.fmt_money(res['total_kg'])} KG，金额 **{store.fmt_money(res['total_amount'])} 元**，大写：{res['rmb_upper']}。")
    if re.match(r"^\d{2}-\d{3}00001A$", str(res.get("order_no") or "")):
        lines.append("提示：本月份在源台账与 Mod 记录中尚无历史单号，系统默认从当月第 1 单起排；如需衔接现场当前流水号，可回复「设置单号起始 90」（或直接发「订单编号 26-01200090A」指定本单编号）。")
    lines.append(f"送货单文件：{res['dn_file']}")
    lines.append(f"回读校验：{res.get('dn_readback_verified')}。可回复「第1行规格22」「第2行规格24」「联系人改成李总」调整（沿用本单号重新出草稿）；确认无误回复「确认入账」（确认后才追加到该客户台账工作副本）；如需同时微信发给某人，回复「确认并发给 微信昵称」。")
    if extra_note:
        lines.append(extra_note)
    return "\n".join(lines), [res["dn_file"]]


def _ensure_biz_data(user_id: int, base: str) -> str:
    if not base or not Path(base).is_dir():
        return ""
    rep = store.get_kv(user_id, "last_import_report", None)
    if not rep or not rep.get("products_observations_total"):
        rep = ensure_imported(user_id, base, force=True)
        return f"（首次使用已先只读扫描源目录 {base}：{rep.get('files_ok')}/{rep.get('workbook_files_total')} 个工作簿导入成功、排除 {rep.get('lock_files_skipped')} 个 ~$ 锁文件，后续增量秒级响应。）\n"
    return ""


def chat(
    user_id: int,
    message: str,
    source_dir: str | None = None,
    llm_call: Callable | None = None,
    session_key: str = "default",
    session_in: dict[str, Any] | None = None,
    persist: bool = True,
    files: Any = None,
) -> dict[str, Any]:
    msg = (message or "").strip()
    sess = dict(session_in) if session_in is not None else _load_sess(user_id, session_key)
    base = _resolve_source_dir(user_id, source_dir or sess.get("source_dir"))
    compact = msg.replace(" ", "")
    files: list[str] = []
    intent = "general"
    reply = ""

    def done(text: str, intent_name: str = "", f_list: list[str] | None = None):
        nonlocal reply, intent, files
        reply = text
        intent = intent_name or intent
        for f in list(f_list or []) + re.findall(r'(/[^\s\n【】（）()]+?\.(?:xlsx|docx|pdf|png))', reply):
            fp = Path(str(f))
            # only auto-attach files produced inside this Mod's own data directory
            if fp.is_file() and str(fp.resolve()).startswith(str(store.data_root(user_id).resolve())) and str(fp) not in files and len(files) < 12:
                files.append(str(fp))
        sess["last_reply"] = reply[:800]
        sess.setdefault("history", []).append({"u": msg[:300], "a": reply[:400]})
        if persist:
            _save_sess(user_id, session_key, sess)
        return {"ok": True, "reply": reply, "response": reply, "intent": intent, "files": files, "session_key": session_key, "session": sess}

    if not msg and files:
        msg = "请处理发来的 Excel 文件并入账"
    if not msg:
        return done("请告诉我您要做什么：查单价、开送货单、确认入账、出对账单、登记收款、导入产品库、核对出货/材料/销售或做单据模板。", "empty")

    # 0) explicit slash/admin & WeChat binding configuration
    if msg.startswith("/") or msg.startswith("绑定微信") or msg.startswith("解绑微信") or msg.startswith("设置源目录"):
        raw = msg.lstrip("/").strip()
        bindings = store.get_kv(user_id, "wechat_bindings", []) or []
        if raw.startswith("设置源目录") or raw.startswith("source_dir"):
            p = raw.replace("设置源目录", "", 1).replace("source_dir", "", 1).strip(" ：:=")
            if not Path(p).is_dir():
                if re.search(r"^[A-Za-z]:[\\/]", p):
                    from . import biz_ext as _bx
                    return done(_bx.try_chat(user_id, p, base, sess)["reply"], "config_win_path")
                return done(f"目录不存在或未找到：{p}（请给完整绝对路径）", "config_error")
            store.set_kv(user_id, "source_dir", p)
            sess["source_dir"] = p
            return done(f"已设置业务源目录为：{p}（桌面原文件只读，不会改动）", "config_source_dir")
        if raw.startswith("绑定微信") or raw.startswith("bind"):
            target = re.sub(r"^(绑定微信|bind)\s*", "", raw).strip()
            if target and target not in bindings:
                bindings.append(target)
                store.set_kv(user_id, "wechat_bindings", bindings)
            return done(f"已把「{target}」加入本会计 Mod 的微信接入与回执名单（当前绑定：{'、'.join(bindings)}）。注意：桌面微信出站还需在桌面 wechat-allowlist.json 允许名单内才会真实发出，我可以帮您核对。", "wechat_bind")
        if raw.startswith("解绑微信") or raw.startswith("unbind"):
            target = re.sub(r"^(解绑微信|unbind)\s*", "", raw).strip()
            bindings = [b for b in bindings if b != target]
            store.set_kv(user_id, "wechat_bindings", bindings)
            return done(f"已解绑「{target}」，当前微信绑定名单：{ '、'.join(bindings) if bindings else '（空，默认不接任何微信消息）' }", "wechat_unbind")
        if raw.startswith("微信状态") or raw.startswith("微信回执"):
            st = outbox_svc.outbox_status(user_id, limit=10)
            conn = store.connect(user_id)
            rc = [dict(r) for r in conn.execute("SELECT item_id, target, ok, detail, error FROM receipts ORDER BY seq DESC LIMIT 5")]
            conn.close()
            return done(f"当前 Mod 微信绑定联系人：{bindings or '（空，不抢校园/客服消息）'}\n出站队列最近状态：{json.dumps(st.get('summary', st), ensure_ascii=False)[:500]}\n最近发送回执：{json.dumps(rc, ensure_ascii=False)[:600]}", "wechat_status")
        # help
        return done(_help_text(), "help")

    # 2) product-library exam / management handlers (3.3) - strongly self-identifying
    plib_hit = qa_product_lib.answer_product_lib(user_id, base, msg, sess)
    if plib_hit:
        return done(plib_hit, "product_lib")

    # 1) explicit directory import / scan commands
    if ("导入" in msg and ("目录" in msg or "/导入" in msg or "/Users/" in msg or re.search(r"[A-Za-z]:[\\/]", msg)) and not any(k in msg for k in ("怎么", "请写出", "能不能", "多少个", "预览", "结构", "为什么"))):
        m_win = re.search(r"[A-Za-z]:[\\/][^\s，。；]+", msg)
        if m_win:
            from . import biz_ext as _bx
            d_win = _bx.try_chat(user_id, msg, base, sess)
            if d_win:
                return done(d_win["reply"], d_win.get("intent") or "import_dir")
        m_dir = re.search(r"(/(?:Users|private|Volumes|tmp)/[^\s，。；]+)", msg) or re.search(r"(?<![\w/])(/[^\s，。；]+)", msg)
        target_dir = m_dir.group(1) if m_dir else base
        if Path(target_dir).is_file():
            target_dir = str(Path(target_dir).parent)
        if Path(target_dir).is_dir():
            rep = ingest.import_directory(user_id, target_dir)
            tscan = templates_svc.scan_templates(user_id, target_dir)
            store.set_kv(user_id, "source_dir", target_dir)
            sess["source_dir"] = target_dir
            return done(
                f"导入完成：源目录={target_dir}\n有效工作簿 {rep['workbook_files_total']} 个，成功 {rep['files_ok']}、失败 {rep['files_failed']}，排除 ~$ 临时锁文件 {rep['lock_files_skipped']} 个。\n"
                f"本次新增价格观察 {rep['products_added_this_run']:,} 条（库内总 {rep['products_observations_total']:,} 条），出货明细新增 {rep['shipment_items_added_this_run']:,} 行（库内 {rep['shipment_items_total']:,} 行），缓存对账单 {rep['statements_cached']} 份。\n"
                f"模板库扫描完成：共 {tscan['total_templates']} 个可用模板（{tscan['by_kind']}）。重复导入幂等，原文件 sha256 未改动。",
                "import_dir",
            )
        return done(f"未找到目录：{target_dir}，请确认路径。", "import_err")

    # 3) multi-doc template exam / multi-doc non-sales templates (3.2)
    is_exam32 = "模板是否存在" in msg or "生成/缺失处理方案" in msg
    if is_exam32:
        md = qa_multi_doc.answer_multi_doc(user_id, base, msg, sess)
        if md:
            return done(md, "multi_doc_exam")

    # 3.5) video full-workflow extensions (strict self-identifying gates inside biz_ext; never steals QA/exams)
    if files or ("请写出" not in msg and "采分点" not in msg and "模板是否存在" not in msg):
        from . import biz_ext as _biz_ext
        ext = _biz_ext.try_chat(user_id, msg, base, sess, llm_call=llm_call, files=files)
        if ext:
            return done(ext["reply"], ext.get("intent") or "biz_ext", ext.get("files") or [])

    # 4) confirmation gate for delivery drafts (explicit user action)
    m_confirm_send = re.search(r"确认并发给\s*([^\s，。]+)", msg)
    if m_confirm_send or compact in ("确认", "确认入账", "确认开单", "确认入台账", "确认写入台账", "确认后入账") or msg.startswith("确认入账 ") or msg.startswith("确认单号"):
        src_note = _ensure_biz_data(user_id, base)
        m_no = re.search(r"(\d{4}-\d{2}-\d{2}-\d{3}|\d{4,}-[A-Za-z0-9\-]+|26-\d+[A-Z]?)", msg)
        o_no = m_no.group(1) if m_no else sess.get("last_draft_order_no")
        conn = store.connect(user_id)
        row = None
        if o_no:
            row = conn.execute("SELECT order_no, unit FROM orders WHERE status='draft' AND order_no=? ORDER BY created_at DESC LIMIT 1", (o_no,)).fetchone()
        if row is None and not m_no:
            row = conn.execute("SELECT order_no, unit FROM orders WHERE status='draft' ORDER BY created_at DESC LIMIT 1").fetchone()
        conn.close()
        if not row:
            return done("没有找到待确认的送货单草稿。您可以先发我开单明细，例如：「给宗南开一张送货单：6821AA 10件×28KG 单价9」", "confirm_none")
        conf = billing.confirm_order(user_id, base, row["unit"], row["order_no"])
        if not conf.get("ok"):
            return done(f"确认入账失败：{conf.get('error')}", "confirm_fail")
        lg = conf.get("ledger") or {}
        msg_out = (
            f"{src_note}送货单 **{conf['order_no']}**（{conf['unit']}）已确认入账：\n"
            f"· 送货单文件：{conf['dn_file']}\n"
            f"· 已追加到台账**工作副本**：《{Path(lg.get('file', conf.get('ledger_file', ''))).name}》工作表「{lg.get('sheet', conf.get('ledger_sheet'))}」第 {'、'.join(str(x) for x in (lg.get('rows') or [conf.get('ledger_rows')]))} 行（金额 {store.fmt_money(conf['total_amount'])} 元，回读一致）。\n"
            f"· 原始桌面台账未改动（工作副本 sha256/源校验见记录）。如需另存/发给客户，回复「把送货单发给 微信昵称」（微信发送封锁期间会改为放桌面）。"
        )
        if m_confirm_send:
            tgt = m_confirm_send.group(1)
            qid = outbox_svc.enqueue(user_id, tgt, f"{conf['unit']} 送货单 {conf['order_no']}（金额 {store.fmt_money(conf['total_amount'])} 元）已确认开好，请查收。", [conf["dn_file"]], source="wuxinghua_delivery")
            if qid.get("blocked"):
                try:
                    desk_dn = store.copy_to_desktop(conf["dn_file"], prefix="送货单_")
                    msg_out += f"\n微信发送功能已暂时封锁，未发往「{tgt}」；送货单已放桌面：{desk_dn}"
                except OSError as exc:
                    msg_out += f"\n微信发送功能已暂时封锁，未发往「{tgt}」；复制到桌面失败：{exc}。原文件：{conf['dn_file']}"
            else:
                msg_out += f"\n已把送货单文件加入微信发送队列（目标「{tgt}」，队列ID {qid.get('id') or qid}），桌面微信泵按允许名单发送并回写回执。"
        sess["last_confirmed_order"] = conf["order_no"]
        return done(msg_out, "confirm_order", [conf["dn_file"], lg.get("file", "")])

    # 5) send previously generated file via WeChat outbox on explicit instruction
    m_send = re.search(r"(?:把|将)?(?:这张|刚才的|这个)?(?:送货单|对账单|报价单|文件)?(?:发|发送)(?:微信)?给?\s*([一-龥A-Za-z0-9_-]{2,15})", msg)
    if m_send and any(w in msg for w in ("发", "发送")) and any(w in msg for w in ("给", "微信", "发到", "发给")) and not ("多少" in msg):
        tgt = m_send.group(1)
        if tgt not in ("微信", "给", "客户", "文件"):
            conn = store.connect(user_id)
            o = conn.execute("SELECT dn_file, order_no, unit, total_amount FROM orders ORDER BY created_at DESC LIMIT 1").fetchone()
            conn.close()
            sdir_out = store.data_root(user_id) / "statements_out"
            st_files = sorted(sdir_out.glob("*.docx"), key=lambda x: x.stat().st_mtime, reverse=True) if sdir_out.is_dir() else []
            f_target = None
            txt_out = ""
            if "对账单" in msg and st_files:
                f_target = str(st_files[0])
                txt_out = f"对账单文件发送（{f_target}）"
            elif o and Path(o["dn_file"]).is_file():
                f_target = o["dn_file"]
                txt_out = f"{o['unit']} 送货单 {o['order_no']}，金额 {store.fmt_money(o['total_amount'])} 元"
            if f_target:
                q = outbox_svc.enqueue(user_id, tgt, f"{txt_out}，请查收附件。", [f_target], source="wuxinghua_user_send")
                if q.get("blocked"):
                    try:
                        desk_f = store.copy_to_desktop(f_target, prefix="送货单_" if "送货单" in msg else "")
                        return done(f"微信发送功能已暂时封锁（仅读取微信文件，做好放桌面），未发往「{tgt}」。\n已把文件复制到桌面：{desk_f}\n原文件：{f_target}", "wechat_send_blocked", [str(desk_f)])
                    except OSError as exc:
                        return done(f"微信发送功能已暂时封锁，未发往「{tgt}」；复制到桌面失败：{exc}。原文件：{f_target}", "wechat_send_blocked", [f_target])
                return done(f"已按您的指令把文件加入微信外发队列（队列ID {q.get('id')}，目标：{tgt}）：\n{f_target}\n桌面微信接收泵每 2 秒拉取一次，发送结果与回执会写回 Mod（发「微信回执」可查最新状态；若提示目标不在名单，请先把「{tgt}」加入桌面微信允许名单 wechat-allowlist.json）。", "wechat_send", [f_target])

    # 6) payment registration (non-query)
    if ("收款" in msg or "回款" in msg or "转了" in msg or "付了" in msg) and not any(qw in msg for qw in ("多少", "几笔", "哪些", "时间", "怎么", "为什么", "吗？")) and not is_exam32:
        m_amt = re.search(r"(\d+(?:\.\d+)?)\s*(?:元|块|w|万)?", msg.replace(",", ""))
        m_amt2 = re.search(r"(\d+(?:\.\d+)?)\s*万", msg)
        if m_amt:
            amt = float(m_amt.group(1)) * (10000 if m_amt2 else 1)
            unit_p = _detect_unit_query(base, msg, sess)
            if unit_p:
                src_note = _ensure_biz_data(user_id, base)
                d_pay = _parse_date_cn(msg)
                rp = billing.record_payment(user_id, unit_p, amt, pay_date=d_pay or None, method="微信转账" if "微信" in msg else "银行/转账", note=msg[:80])
                return done(
                    f"{src_note}已登记一笔收款：**{unit_p}** 收款 **{store.fmt_money(rp['amount'])} 元**（大写：{store.rmb_upper(rp['amount'])}），日期 {rp['biz_date']}，方式 {rp['method']}。\n"
                    f"已写入 Mod 收款流水并追加到《AI收款登记表.xlsx》：{rp['register_file']}（桌面老台账未改）。\n"
                    f"后续生成该客户对账单时，该笔收款会自动计入“已收”抵扣欠款。如需现在出一份最新对账单，直接说「给{unit_p[:2]}出一份最新对账单」。",
                    "record_payment",
                    [rp["register_file"]],
                )
            return done(f"收到收款金额 {store.fmt_money(amt)} 元，但这句话里没有指明是**哪位客户**付的款。请补充客户名称（例如「宗南微信转了 {amt:g} 元」），我确认后再登记，避免记错户头。", "record_payment_clarify")

    # 7) natural delivery-note creation (non-exam, not questions about existing shipment totals)
    is_dn_create = (
        ("送货单" in msg and any(v in msg for v in ("开", "做", "打", "出", "生成", "来一张", "来一张", "帮我")))
        or ("开单" in msg)
    ) and not any(w in msg for w in ("模板是否", "请写出", "对得上", "出货总额", "出货总金额", "多少行"))
    if is_dn_create:
        unit_q = _detect_unit_query(base, msg, sess) or sess.get("last_draft_unit") or ""
        raw_items = _parse_items_regex(msg)
        parsed_llm = None
        if (not raw_items or not unit_q) and llm_call and any(ch.isdigit() for ch in msg):
            parsed_llm = _parse_items_llm(llm_call, msg)
        if parsed_llm:
            unit_q = unit_q or (parsed_llm.get("unit") or "")
            if not raw_items:
                raw_items = [it for it in parsed_llm.get("items", []) if it.get("qty")]
        if not unit_q:
            return done("开送货单前需要先确认**购货单位（客户）**。请告诉我是哪家客户（例如：宗南、澜宇、迎扬、七彩乐园、新旺博旺等），以及发货的型号、件数、规格/KG、单价（不给单价我就按该客户报价优先自动查）。", "delivery_need_unit")
        if not raw_items:
            # if user asked for empty/template delivery without details, delegate to multi_doc draft generator
            md = qa_multi_doc.answer_multi_doc(user_id, base, msg, sess)
            if md:
                return done(md, "delivery_template_only")
            return done(f"已确认客户是「{unit_q}」。请把发货明细发我，例如：`6821AA 10件×28KG，单价9；6827B 5件×25KG`（单价省略时我按报价优先自动查，查不到会如实问您，绝不瞎填）。", "delivery_need_items")
        src_note = _ensure_biz_data(user_id, base)
        od = _parse_date_cn(msg)
        from .order_parse import parse_contact as _parse_contact
        res = billing.create_delivery(user_id, base, unit_q, raw_items, order_date=od or None, contact_person=_parse_contact(msg), confirm=False, request_id=None, order_mode="video")
        if not res.get("ok"):
            miss = res.get("missing") or []
            m_lines = [f"送货单**未生成**：{res.get('error', '')}（遵循铁律：缺单价或缺规格时不编造）。"]
            for m_it in miss:
                m_lines.append(f"· 缺项：型号 {m_it.get('model') or '无'} / 名称 {m_it.get('name') or '未给'} → {m_it.get('reason')}")
                for cand in (m_it.get("candidates") or [])[:3]:
                    m_lines.append(f"    相近历史参考（需您确认是否采用）：{cand.get('model_number')} {cand.get('name')} {cand.get('price')} 元（{cand.get('basis')}，{cand.get('source_sheet')}第{cand.get('source_row')}行）")
            m_lines.append("请补充缺失的单价或每件规格（KG），或直接告诉我“这批按 X 元/KG 开”，我立刻重出草稿。")
            return done("\n".join(m_lines), "delivery_missing", )
        sess["last_draft_order_no"] = res["order_no"]
        sess["last_draft_unit"] = res["unit"]
        sess["last_unit"] = res["unit"]
        draft_rec = {
            "order_no": res["order_no"], "unit_query": unit_q,
            "raw_items": [{"model": it["model"], "name": it["name"], "qty": it["qty"], "spec": it["spec"], "price": it["price"], "unit_name": it.get("unit_name")} for it in res["items"]],
            "order_date": res["order_date"], "contact": res.get("contact_person"), "ts": store.now(),
        }
        sess["last_draft"] = draft_rec
        store.set_kv(user_id, "last_draft_session", draft_rec)
        txt, fls = _fmt_delivery_draft(res)
        return done(src_note + txt, "delivery_draft", fls)

    # 8) natural statement generation (produce docx/xlsx files, non-query)
    is_stmt_gen = "对账单" in msg and any(v in msg for v in ("出一份", "做一份", "生成", "开一份", "打一份", "重制", "按同样格式", "按宗南")) and not any(w in msg for w in ("多少", "一样吗", "差在哪", "对得上吗"))
    if is_stmt_gen:
        unit_q = _detect_unit_query(base, msg, sess)
        if not unit_q:
            return done("请告诉我要给**哪位客户**出对账单（例如：给宗南出一份截至 2026 年 9 月底的对账单）。", "stmt_need_unit")
        src_note = _ensure_biz_data(user_id, base)
        pe = _parse_period_end(msg)
        mk = billing.make_statement(user_id, base, unit_q, period_end=pe or None)
        if not mk.get("ok"):
            return done(f"对账单生成未成功：{mk.get('error', '未知原因')}", "stmt_gen_fail")
        txt = (
            f"{src_note}已为 **{mk['unit']}** 生成对账单（截止日期 {mk['period_end']}）：\n"
            f"· Word 对账单（版式来源：{mk['docx_template_used']}）：{mk['docx_file']}\n"
            f"· 配套 Excel 明细表：{mk['xlsx_file']}\n"
            f"· 关键数字（代码 Decimal 计算）：往期/期初结转欠款 {store.fmt_money(mk['opening_balance'])} 元 + 当期新增/期间货款 {store.fmt_money(mk['period_sales'])} 元 − 累计/当期收款 {store.fmt_money(mk['period_payments'])} 元 = **期末欠款 {store.fmt_money(mk['closing_balance'])} 元**（恒等式核对：结转+新增−收款=期末）\n"
            f"· 大写金额：{mk['closing_rmb_upper']}\n"
            f"· 回读校验：docx={mk['readback_docx_ok']}、xlsx={mk['readback_xlsx_ok']}；桌面原始对账单与台账 sha256 未变。\n"
            f"提示：对外发客户前请确认旧尾款/往来口径（如历史 727 尾款是否清零）。需要发微信请回复「把对账单发给 微信昵称」。"
        )
        sess["last_unit"] = unit_q
        return done(txt, "statement_gen", [mk["docx_file"], mk["xlsx_file"]])

    # 9) non-exam multi-doc template requests (采购/收据/标签/生产/考勤/盘存/销售汇总/合同/排班/质检 etc.)
    if any(k in msg for k in qa_multi_doc._DOC_KEYS) or "按模板" in msg or "模板" in msg:
        # avoid swallowing pure 对账单/送货单 price questions which belong to statement QA below
        if not (("对账单" in msg or "送货单" in msg) and any(q in msg for q in ("多少", "几笔", "欠多少", "还欠", "一样吗", "总额"))):
            md = qa_multi_doc.answer_multi_doc(user_id, base, msg, sess)
            if md:
                return done(md, "multi_doc")

    # 10) core business multi-turn QA: run shipment/material/sales cross-file QA first (it has strict unit+keyword guards), then statement QA
    src_note = _ensure_biz_data(user_id, base)
    ship_ans = qa_sales_shipment.answer_shipment(user_id, base, msg, sess)
    if ship_ans:
        sess["last_unit"] = sess.get("ship_unit") or sess.get("last_unit") or ""
        return done(src_note + ship_ans, "biz_shipment_sales_qa")

    is_stmt_q = any(k in msg for k in ("对账单", "尾款", "副本", "期末欠款", "累计欠款", "几笔收款", "这几笔收款", "当年新增")) or (
        ("欠款" in msg or "还欠" in msg) and not any(w in msg for w in ("台账", "模板"))
    ) or (
        sess.get("stmt_main_path") and len(compact) <= 45 and (
            ("截止" in msg and "多少" in msg) or ("之后" in msg and "款" in msg) or ("几笔" in msg and "款" in msg)
        )
    )
    if is_stmt_q:
        st_ans = qa_statements.answer(user_id, base, msg, sess)
        if st_ans:
            return done(src_note + st_ans, "biz_statement_qa")

    # 11) price lookup / customer info / balance from ledger / product summary export
    if "多客户价格汇总" in msg or "导出产品" in msg:
        ensure_imported(user_id, base)
        p = export_price_summary(user_id)
        return done(f"已导出多客户产品价格汇总表：{p}\n含「客户汇总 / 产品价格总表 / 差异与待确认」三张工作表，已回读验证。", "export_price", [p])

    m_price = re.search(r"(?:查|查一下|问一下)?\s*([\dA-Za-z#*\-（）()]{2,20})\s*(?:的)?(?:单价|价格|报价|多少钱)", msg)
    if ("单价" in msg or "报价" in msg or "什么价" in msg or "多少钱一桶" in msg or "多少钱一公斤" in msg) and not any(w in msg for w in ("材料金额", "总销售金额", "购货金额", "实收款")):
        unit_q = _detect_unit_query(base, msg, sess, allow_last=False)
        if unit_q and m_price:
            model_q = m_price.group(1).strip("的")
            if model_q in ("客户", "产品", "型号"):
                model_q = ""
            src_note = _ensure_biz_data(user_id, base)
            u_resolved, cands_u = ingest.resolve_unit(user_id, unit_q, base)
            u_use = u_resolved or unit_q
            lk = ingest.lookup_price(user_id, u_use, model=model_q)
            if not lk.get("found") and u_use != unit_q:
                lk = ingest.lookup_price(user_id, unit_q, model=model_q)
                u_use = unit_q
            if lk.get("found"):
                r = lk["record"]
                b_txt = "报价表报价（报价优先）" if r["basis"] == "quote" else "最近正数成交（该型号无有效报价或按匹配规则取成交兜底）"
                return done(
                    f"{src_note}查到了：**{u_use}** 型号 **{model_q or r['model_number']}**（{r['name']}）当前按规则取价为 **{store.fmt_money(r['price'])} 元**。\n"
                    f"· 取价依据：{b_txt}（匹配方式：{lk['matched_by']}；同客户同匹配键候选观察共 {lk['candidate_count']} 条）\n"
                    f"· 精确来源：《{r['source_file']}》工作表「{r['source_sheet']}」第 {r['source_row']} 行，列「{r['price_label']}」，业务日期/报价日期 {r['source_date'] or '未标注'}（规格/重量：{r['specification'] or '未单列'}）。\n"
                    f"需要按这个价格直接开送货单的话，把件数和规格发我就行。",
                    "lookup_price",
                )
            c_txt = "；".join(f"{c['model_number']} {c['name']} {c['price']}元（{c['basis']}）" for c in (lk.get("candidates") or [])[:5]) or "无相近候选"
            return done(f"{src_note}在「{u_use}」的价格库中**未查到**型号「{model_q}」的报价或成交记录，我不会编造价格。相近记录参考：{c_txt}。\n您可以直接告诉我本次开单价（例如“按 9.5 元开”），我会标注为“用户指定单价”写入草稿供您确认。", "lookup_price_miss")

    # 12) generic customer info / recent orders / ledger balance query (e.g. 名品 information and欠款)
    if any(w in msg for w in ("客户的信息", "欠款情况", "还欠多少", "最新欠款", "台账余额")) and not is_stmt_q:
        unit_q = _detect_unit_query(base, msg, sess)
        if unit_q:
            stmts = reconcile.match_statements(reconcile.load_statements(user_id, base), unit_q)
            stmts = [s for s in stmts if not s["is_copy"]] or stmts
            out_l = []
            if stmts:
                st = reconcile.pick_period_statement(stmts)
                f = reconcile.facts(st)
                out_l.append(f"最近已打印 Word 对账单：《{st['filename']}》（截止 {st['cutoff_date']}）期末欠款 **{store.fmt_money(f['total_bal'])} 元**，表内累计欠款 {store.fmt_money(f['total_debit'] or 0)} 元、累计收款 {store.fmt_money(f['total_credit'] if f['total_credit'] is not None else f['receipt_sum'])} 元。")
            else:
                out_l.append("未找到该客户的已打印 Word 对账单。")
            conn = store.connect(user_id)
            es = conn.execute(
                "SELECT kind, COALESCE(SUM(amount),0) s, COUNT(*) c FROM entries WHERE unit LIKE ? GROUP BY kind", (f"%{unit_q[:2]}%",)
            ).fetchall()
            conn.close()
            sale_s = next((float(r["s"]) for r in es if r["kind"] == "sale"), 0.0)
            pay_s = next((float(r["s"]) for r in es if r["kind"] == "payment"), 0.0)
            out_l.append(f"本系统确认入账流水（另计于工作副本）：新确认销售 {store.fmt_money(sale_s)} 元、登记收款 {store.fmt_money(pay_s)} 元。若给新对账单日期，我可以直接合并两者出新对账单。")
            return done(src_note + "\n".join(out_l), "customer_info")

    # 13) LLM fallback with strict accounting guardrails (uses knowledge + session context, never fabricates business numbers)
    if llm_call:
        hist_txt = "\n".join(f"用户：{h['u']}\n会计：{h['a'][:200]}" for h in (sess.get("history") or [])[-4:])
        try:
            r = llm_call(
                f"{SYS_FALLBACK}\n\n最近对话上下文（仅供理解指代，不要复述数字到新结论里）：\n{hist_txt}\n\n用户本轮消息：{msg}\n请简洁专业地用中文回答；若涉及查账/开单/金额而现有工具未给出数值，请明确引导用户提供具体指令（不要自己编造数字）。"
            )
            txt = (r.get("content") if isinstance(r, dict) else str(r)) or ""
            if txt.strip():
                return done(txt.strip(), "llm_fallback")
        except Exception:
            pass

    return done(
        "我暂时没完全确定您这条指令对应的操作，给您最常用的几类说法（直接照着说就行）：\n"
        "1）查价：「查一下宗南 6821AA 的单价」\n"
        "2）开送货单：「给宗南开一张送货单：6821AA 10件×28KG，单价9」→ 出草稿后您回「确认入账」\n"
        "3）出对账单：「给七彩乐园出一份截至 2026 年 6 月底的对账单」\n"
        "4）记收款：「宗南微信转了 5000」\n"
        "5）查账对账：「宗南截止 2026 年 10 月的对账单最终欠款是多少」\n"
        "6）产品库/模板：「把16个客户工作簿导入产品库」「按模板做一份采购单/生产单/标签」\n"
        "输入 /help 查看全部指令与微信绑定方法。",
        "fallback_menu",
    )


def _help_text() -> str:
    return (
        "我是「五星花定制会计」（基于 XC 智能会计底座定制）。常用指令：\n"
        "· 查单价：查宗南 6821AA 单价\n"
        "· 开送货单：给宗南开一张送货单：6821AA 10件×28KG 单价9（先出草稿，不改原件）\n"
        "· 确认入台账：确认入账 / 确认并发给 文件传输助手（写入客户台账工作副本，原表 sha256 不变）\n"
        "· 出对账单：给宗南出一份截至 2026 年 9 月底的对账单（出 Word+Excel）\n"
        "· 记收款：宗南微信转了 3000（记入 Mod 收款流水与 AI收款登记表）\n"
        "· 发文件：把送货单发给 文件传输助手 / 微信回执（微信发送暂时封锁时改为把文件放桌面）\n"
        "· 导入源目录：/导入 /Users/a4243342/Desktop/2026.10月综合系列\n"
        "· 设置源目录：/设置源目录 <绝对路径>\n"
        "· 微信绑定（默认空名单，绝不抢校园/客服消息）：绑定微信 昵称、解绑微信 昵称、微信状态\n"
        "· 产品库/模板考卷：支持多客户产品库批量导入规则与报价优先查价、16 类单据模板复用/缺失通用草稿、业务对话 12 题多轮对账与差异核查。\n"
        "· 五星花视频全流程扩展：金汉武/迎扬别名开单与桶规格换算、第1行规格22多轮改单、设置单号起始 N、折点汇总（26年回款90%）、"
        "材料入库/付材料款/贾总已付（先草稿再「确认材料入账」写 Mod 材料副本）、供应商材料余款与月结汇总、"
        "色漆编号查询与 87.5×60mm 标签 PNG/PDF/BarTender 数据源（「确认打印标签」才打印、「把标签发给 联系人」微信发图）、微信收 Excel 草稿确认入账。"
    )
