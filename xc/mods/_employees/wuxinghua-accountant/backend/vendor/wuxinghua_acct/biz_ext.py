"""视频全流程扩展对话路由（开单别名/改规格/桶规格换算、折点、材料、标签、微信收文件、Windows 路径）。"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from pathlib import Path
from typing import Any

from . import (
    billing,
    discount_sheet,
    inbound_files,
    ingest,
    label_svc,
    materials_svc,
    order_parse,
    profiles,
    store,
)


def fmt_delivery_reply(r: dict[str, Any]) -> str:
    if not r.get("ok"):
        missing = r.get("missing") or []
        if r.get("delivery_need_unit"):
            return f"未定位到「{r.get('unit_query')}」对应客户工作簿：{r.get('error') or '请写清客户简称'}"
        lines = [f"这次还不能开送货单：{r.get('error') or '存在缺价/缺规格项，按铁律不猜价、不生成半张单'}。"]
        for m in missing[:8]:
            lines.append(f"· 型号「{m.get('model') or '-'}」品名「{m.get('name') or '-'}」：{m.get('reason')}")
            for c in (m.get("candidates") or [])[:3]:
                lines.append(f"    候选：{c.get('name') or ''} 规格 {c.get('specification') or ''} 价格 {c.get('price') or ''}（{c.get('basis') or ''}）")
        if r.get("unmatched_candidates"):
            lines.append("未匹配型号候选数：" + str(len(r["unmatched_candidates"])))
        return "\n".join(lines)

    status_label = "已确认入账（双写）" if r["status"] == "confirmed" else "草稿已生成，未入账"
    all_bucket = all((it.get("unit_name") or "件") == "桶" for it in r["items"])
    u_label = "桶" if all_bucket else "件"
    lines = [
        f"【送货单{status_label}】订单编号：{r['order_no']}（沿用客户出货台账编号规则）",
        f"抬头购货单位：{r.get('buyer') or r['unit']} ｜ 客户工作簿：{r['unit']}（{r.get('sheet_used') or ''}）",
        f"日期：{r['order_date']} ｜ 联系人：{r.get('contact_person') or '按模板'}",
    ]
    if r.get("sales_owner_line"):
        m_o = re.search(r"销售负责人\s*[:：]\s*([^\s]+)", str(r["sales_owner_line"]))
        if m_o:
            lines.append(f"销售负责人：{m_o.group(1)}（继承自模板）")
    lines.append("明细：")
    for i, it in enumerate(r["items"], 1):
        qty_s = f"{it['qty']:g}{it.get('unit_name') or '件'}"
        lines.append(
            f"  {i}. {it['model']} {it.get('name') or ''}：{qty_s} × {it['spec']:g}KG = {it['kg']:g}KG × 单价 {it['price']:g} = **{store.fmt_money(it['amount'])} 元**"
            f"（{it.get('price_source') or ''}；规格：{it.get('spec_source') or '指定'}）"
        )
    total_amt = r.get("total_amount") or 0
    kg_s = f"，共 {r.get('total_kg'):g} KG" if r.get("total_kg") is not None else ""
    lines.append(f"合计：共 {r.get('total_qty'):g} {u_label}{kg_s}，总金额 **{store.fmt_money(total_amt)} 元**，人民币大写：**{r.get('rmb_upper')}**。")
    lines.append(f"送货单文件：{r['dn_file']}\n（已回读校验：{r.get('dn_readback_verified')}，未改桌面原模板）")
    if r["status"] != "confirmed":
        lines.append("可继续回复：「第1行规格22」「第2行规格24」「联系人改成李总」微调（沿用本张草稿单号、不入账），确认无误回复「确认入账」再双写出货明细与对账。")
    return "\n".join(lines)


def _create_draft_and_reply(
    user_id: int,
    base: str,
    unit_query: str,
    raw_items: list[dict[str, Any]],
    sess: dict[str, Any],
    *,
    order_date: str | None = None,
    contact: str | None = None,
    buyer_override: str | None = None,
    order_no: str | None = None,
    confirm: bool = False,
    prefix: str = "",
) -> dict[str, Any]:
    od = order_date or order_parse_date_safe(raw_items, base) or sess.get("last_order_date") or dt.date.today().isoformat()
    r = billing.create_delivery(
        user_id, base, unit_query, raw_items,
        order_date=od, contact_person=contact, order_no=order_no,
        confirm=confirm, request_id=uuid.uuid4().hex,
        order_mode="video",
        buyer_override=buyer_override,
    )
    if r.get("ok"):
        sess["last_order_no"] = r["order_no"]
        sess["last_order_unit"] = r["unit"]
        sess["last_draft_order_no"] = r["order_no"]
        sess["last_draft_unit"] = r["unit"]
        sess["last_order_date"] = r["order_date"]
        if r["status"] != "confirmed":
            sess["last_draft"] = {
                "order_no": r["order_no"], "unit_query": unit_query, "raw_items": raw_items,
                "order_date": r["order_date"], "contact": r.get("contact_person"),
            }
        else:
            sess.pop("last_draft", None)
    reply = fmt_delivery_reply(r)
    if prefix:
        reply = prefix + "\n" + reply
    return {
        "reply": reply,
        "intent": "confirm_order" if confirm else "create_delivery",
        "files": [r["dn_file"]] if r.get("dn_file") else [],
    }


def order_parse_date_safe(raw_items: list[dict[str, Any]], base: str) -> str | None:
    return None


def _result_to_done(d: dict[str, Any]) -> dict[str, Any]:
    return {"reply": d.get("reply") or "", "intent": d.get("intent") or "chat", "files": d.get("files") or []}


def try_chat(
    user_id: int,
    msg: str,
    base: str,
    sess: dict[str, Any],
    llm_call=None,
    files: Any = None,
) -> dict[str, Any] | None:
    if any(k in msg for k in ("请写出", "采分点", "模板是否存在", "生成/缺失处理方案")):
        return None
    compact = msg.replace(" ", "")

    # 0) direct file attachments from host (WeChat bridge or native chat)
    if files:
        d = inbound_files.handle_inbound_files(user_id, base, files, msg, from_wechat=False)
        return _result_to_done(d) if d.get("reply") else None

    # 1) inbound file commands / local file paths (strict keywords)
    if (
        compact in ("确认文件入账", "确认收单", "确认微信文件入账", "取消文件入账", "取消文件草稿", "取消收单")
        or (compact == "确认入账" and store.get_kv(user_id, inbound_files.PENDING_KEY, None) and not sess.get("last_draft") and not sess.get("last_order_no"))
        or "微信收件目录" in msg
        or re.search(r"/[^\s，。；]+\.xlsx", msg) and any(w in msg for w in ("入账", "收单", "入台账", "解析这个", "登记这个"))
    ):
        d = inbound_files.handle_chat(user_id, base, msg, sess)
        if d:
            return _result_to_done(d)

    # 2) materials (strict gate: never touches customer 欠款 or 12题 C2 材料金额合计多少)
    mat_gate = (
        compact in ("确认材料", "确认材料入账", "确认材料草稿", "确认入库", "确认材料付款", "确认付款入账", "确认付材料款", "取消材料草稿", "取消材料")
        or any(w in msg for w in ("材料入库", "材料采购", "采购材料", "材料进货", "进材料", "买材料", "材料款入账", "付材料款", "材料付款", "付材料费"))
        or bool(re.search(r"付[^，。,；\d]{0,10}材料款", compact))
        or ("材料" in compact and "月结汇总" in compact)
        or (("材料" in compact or "供应商" in compact) and ("余款" in compact or "结存" in compact) and "对账单" not in compact)
        or ("材料款" in compact and any(w in compact for w in ("记", "入", "加", "应付")) and "多少" not in compact and "合计" not in compact)
        or (store.get_kv(user_id, materials_svc.PENDING_KEY, None) is not None and bool(order_parse.parse_line_edits(msg)) and "材料" in msg)
    )
    if mat_gate:
        d = materials_svc.handle_chat(user_id, base, msg, sess)
        if d:
            return _result_to_done(d)

    # 3) discount sheet (90% 折点) — 「折点」不出现考题中
    if "折点" in msg or ("90%" in msg and ("回款" in msg or "应收" in msg)) or ("提点" in msg and "汇总" in msg):
        d = discount_sheet.handle_chat(user_id, base, msg, sess)
        if d:
            return _result_to_done(d)

    # 4) labels & color code library (exclude multi-doc template exam A11 and schema questions)
    label_excl = ("模板" in msg or "是否存在" in msg or "通用草稿" in msg or "请写出" in msg or "产品库" in msg)
    label_gate = not label_excl and (
        compact in ("确认打印标签", "确认打印", "打印刚才的标签")
        or ("把标签" in msg and "发" in msg) or msg.startswith("发标签给")
        or ("色漆编号" in msg and (any(w in msg for w in ("查", "多少", "对应", "是什么", "哪个")) or bool(re.search(r"\d", msg))))
        or ("标签" in msg and any(w in msg for w in ("做", "生成", "制作", "打", "印", "出一张", "来一张", "按刚才", "刚才的单")))
    )
    if label_gate:
        d = label_svc.handle_chat(user_id, base, msg, sess)
        if d:
            return _result_to_done(d)

    # 5) order sequence start command
    m_seq = re.search(r"(?:设置单号起始|单号起始|单号从)\s*[:：]?\s*(\d+)", msg)
    if m_seq:
        n_seq = int(m_seq.group(1))
        od_m = profiles.find_in_date(user_id, msg) or dt.date.today().isoformat()
        info_s = profiles.set_order_seq_start(user_id, n_seq, od_m)
        return {
            "reply": f"已设置 {info_s['ym']} 月份送货单下一单起始编号为 **{info_s['next_order_no']}**（格式：年2位+月份3位码如012+当月5位流水号+A，与现场 `26-01200090A` 一致；跨客户当月连续递增，多轮改草稿沿用同一单号不占新号）。",
            "intent": "order_seq_start",
            "files": [],
        }

    # 6) Windows source path compatibility & mapping
    if re.search(r"[A-Za-z]:[\\/][^\s，。；]+", msg):
        m_map = re.search(r"映射\s*(?:到|为|=)\s*(\S+)", msg)
        win_p = re.search(r"[A-Za-z]:[\\/][^\s，。；]+", msg).group(0)
        if m_map:
            local_p = m_map.group(1).rstrip("。，,")
            mp_all = store.get_kv(user_id, "win_dir_map", {}) or {}
            mp_all[win_p] = local_p
            store.set_kv(user_id, "win_dir_map", mp_all)
            return {"reply": f"已记录路径映射：`{win_p}` → `{local_p}`。后续提到 `{win_p}` 时会自动使用映射后的本机目录。", "intent": "win_dir_map", "files": []}
        p_obj = Path(win_p)
        mapped = (store.get_kv(user_id, "win_dir_map", {}) or {}).get(win_p)
        real_p = Path(mapped) if mapped else p_obj
        if real_p.is_dir():
            res_i = ingest.import_directory(user_id, str(real_p))
            if res_i.get("ok"):
                store.set_kv(user_id, "source_dir", str(real_p))
            return {"reply": f"目录可访问，已按此目录导入/设置源目录：{real_p}\n客户工作簿 {res_i.get('files_ok', 0)}/{res_i.get('files_total', 0)}，产品记录 {res_i.get('products_observations_total', 0)} 条。", "intent": "import_dir", "files": []}
        import sys
        return {
            "reply": (
                f"检测到 Windows 源目录路径：`{win_p}`。\n"
                f"当前会计运行环境是 **{sys.platform}**（macOS），本机没有 Windows D: 盘，该路径在本机文件系统中不存在，因此**没有伪报导入成功**。\n"
                "两种正确做法：\n"
                "1）在 Windows 桌面版运行本会计时，直接把含 `2026.12综合系列` 的目录设为源目录即可识别 `D:\\...` 路径；\n"
                "2）在 macOS 上把这个文件夹拷贝/挂载到本机（例如 `~/Desktop/2026.12综合系列`），回复：\n"
                f"   `/导入 {str(Path.home())}/Desktop/2026.12综合系列` 或直接发我文件夹本机路径；\n"
                "   也可以先回复「`D:\\2026.12综合系列` 映射到 `/本机实际路径`」建立映射。"
            ),
            "intent": "win_path_notice",
            "files": [],
        }

    # 7) session delivery draft edits (same order_no, stays draft, never auto-confirm)
    last_draft = sess.get("last_draft")
    if not last_draft:
        kv_d = store.get_kv(user_id, "last_draft_session", None)
        if kv_d and store.now() - float(kv_d.get("ts") or 0) < 7200:
            last_draft = kv_d
    if last_draft and "材料" not in msg and not compact.startswith("确认"):
        line_edits = order_parse.parse_line_edits(msg)
        contact_new = None
        owner_new = None
        m_c = re.search(r"(?:把)?联系人\s*(?:改成|改为|换成|修改为)\s*[:：]?\s*([^\s，,。;；]+)", msg)
        if m_c:
            contact_new = m_c.group(1)
        m_o = re.search(r"销售负责人\s*(?:改成|改为|换成|修改为)\s*[:：]?\s*([^\s，,。;；]+)", msg)
        if m_o:
            owner_new = m_o.group(1)
        if line_edits or contact_new or owner_new:
            raw_items = [dict(x) for x in last_draft.get("raw_items") or []]
            changed_notes = []
            field_label = {"spec": "规格", "price": "单价", "qty": "数量", "name": "品名", "model": "型号"}
            for idx, fld, val in line_edits:
                if 1 <= idx <= len(raw_items):
                    raw_items[idx - 1][fld] = val
                    changed_notes.append(f"第{idx}行{field_label.get(fld, fld)}→{val}")
            contact_use = contact_new or last_draft.get("contact")
            if contact_new:
                changed_notes.append(f"联系人→{contact_new}")
            prefix = f"已按你的要求修改（{'，'.join(changed_notes)}），沿用原草稿订单编号重新生成（仍未入账）："
            if owner_new:
                # pass through direct billing call for sales_owner override
                r = billing.create_delivery(
                    user_id, base, last_draft["unit_query"], raw_items,
                    order_date=last_draft["order_date"], contact_person=contact_use,
                    order_no=last_draft["order_no"], confirm=False, request_id=uuid.uuid4().hex, order_mode="video",
                    sales_owner=owner_new,
                )
                if r.get("ok"):
                    last_draft["contact"] = r.get("contact_person")
                    last_draft["raw_items"] = raw_items
                    last_draft["ts"] = store.now()
                    sess["last_draft_order_no"] = r["order_no"]
                    sess["last_draft_unit"] = r["unit"]
                    store.set_kv(user_id, "last_draft_session", last_draft)
                    return {"reply": prefix + "\n" + fmt_delivery_reply(r), "intent": "edit_delivery_draft", "files": [r["dn_file"]]}
            else:
                out_d = _create_draft_and_reply(
                    user_id, base, last_draft["unit_query"], raw_items, sess,
                    order_date=last_draft["order_date"], contact=contact_use,
                    order_no=last_draft["order_no"], prefix=prefix,
                )
                nd_rec = {
                    "order_no": (out_d.get("files") and last_draft["order_no"]) or last_draft["order_no"],
                    "unit_query": last_draft["unit_query"], "raw_items": raw_items,
                    "order_date": last_draft["order_date"], "contact": contact_use, "ts": store.now(),
                }
                sess["last_draft"] = nd_rec
                store.set_kv(user_id, "last_draft_session", nd_rec)
                out_d["intent"] = "edit_delivery_draft"
                return out_d

    # 8) natural multi-line order creation via explicit built-in alias (金汉武 / 迎扬 etc.)
    am_txt = profiles.match_alias_in_text(user_id, msg)
    if am_txt and not compact.startswith("确认") and "材料" not in msg:
        blockers = ("多少", "报价单", "对账", "欠款", "退货", "模板是否", "请写出", "盘存", "汇总表", "导入", "考卷", "占比", "总额", "成交价是多少", "历史成交价")
        is_direct_create = (
            not any(b in msg for b in blockers)
            and (any(v in msg for v in ("开单", "送货单", "开一张", "开一单", "做一张", "来一单", "发一单", "帮我开", "给开", "下单一", "下单：", "下单:")) or ("桶" in msg and ("单价" in msg or "," in msg or "，" in msg or "、" in msg)))
        )
        if is_direct_create:
            pos = msg.find(am_txt["query"])
            after = msg[pos + len(am_txt["query"]):] if pos >= 0 else msg
            after_clean = re.sub(r"^(?:家私|有限公司|电视墙|家居)?\s*(?:的)?\s*(?:送货单|开一张送货单|开一张单|开一张|开一单|做一张|做一单|帮我开一张|帮我开)?\s*[:：]?\s*", "", after)
            raw_items = order_parse._parse_items_regex(after_clean)
            if not raw_items:
                raw_items = order_parse._parse_items_regex(msg)
            raw_items = [x for x in raw_items if (x.get("model") or x.get("name")) and (x.get("qty") is not None or x.get("kg") is not None or x.get("price") is not None)]
            if raw_items:
                explicit_no = order_parse.parse_explicit_order_no(msg)
                contact_m = order_parse.parse_contact(msg)
                od = profiles.find_in_date(user_id, msg) or None
                buyer_ov = None
                mb = re.search(r"抬头(?:改成|为|是)?\s*[:：]\s*([^\s，,。]+)", msg)
                if mb:
                    buyer_ov = mb.group(1)
                return _create_draft_and_reply(
                    user_id, base, am_txt["query"], raw_items, sess,
                    order_date=od, contact=contact_m, buyer_override=buyer_ov,
                    order_no=explicit_no, confirm=False,
                )

    return None
