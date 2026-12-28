"""微信/对话收到的 Excel 文件只读解析 → 草稿 → 确认写入 Mod 台账副本（绝不改原文件）。"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from . import billing, ingest, profiles, store

PENDING_KEY = "pending_inbound_file"


def default_inbox_dirs(user_id: int, base: str) -> list[Path]:
    dirs: list[Path] = []
    for d in store.get_kv(user_id, "wechat_inbox_dirs", []) or []:
        dirs.append(Path(str(d)).expanduser())
    home = Path.home()
    dirs.extend([
        home / "Downloads",
        home / "Desktop",
        home / "Documents",
        Path(base),
    ])
    wx_base = home / "Library/Containers/com.tencent.xinWeChat/Data/Library/Application Support/com.tencent.xinWeChat"
    if wx_base.is_dir():
        # find version/hash folders without deep recursive scan
        try:
            for vdir in list(wx_base.iterdir())[:5]:
                if not vdir.is_dir():
                    continue
                for acct in list(vdir.iterdir())[:6]:
                    mt = acct / "Message" / "MessageTemp"
                    if mt.is_dir():
                        dirs.append(mt)
        except OSError:
            pass
    return [d for d in dirs if d.is_dir()]


def locate_by_name(user_id: int, fname: str, base: str) -> Path | None:
    if not fname:
        return None
    hits: list[Path] = []
    for d in default_inbox_dirs(user_id, base):
        try:
            direct = d / fname
            if direct.is_file():
                hits.append(direct)
            # bounded globs (no full recursive walk over big folders)
            for pat in (f"*/{fname}", f"*/*/{fname}", f"*/File/{fname}", f"*/*/File/{fname}"):
                for p in d.glob(pat):
                    if p.is_file():
                        hits.append(p)
        except OSError:
            continue
    if not hits:
        return None
    hits = sorted(set(hits), key=lambda p: p.stat().st_mtime, reverse=True)
    return hits[0]


def resolve_files(user_id: int, base: str, files: Any) -> tuple[list[Path], list[str]]:
    if files is None:
        return [], []
    if isinstance(files, (str, dict)):
        files = [files]
    found: list[Path] = []
    missing: list[str] = []
    for item in files or []:
        path_str = ""
        name_str = ""
        if isinstance(item, dict):
            for k in ("path", "file_path", "local_path", "abs_path", "filepath", "file"):
                v = item.get(k)
                if isinstance(v, str) and v.strip():
                    path_str = v.strip()
                    break
            for k in ("name", "filename", "file_name", "title"):
                v = item.get(k)
                if isinstance(v, str) and v.strip():
                    name_str = v.strip()
                    break
        elif isinstance(item, str):
            path_str = item.strip()
        p = Path(path_str).expanduser() if path_str else None
        if p and p.is_file():
            found.append(p)
            continue
        fn = name_str or (p.name if p else "")
        lp = locate_by_name(user_id, fn, base) if fn else None
        if lp:
            found.append(lp)
        else:
            missing.append(fn or path_str or str(item))
    return found, missing


def _cell_str(v: Any) -> str:
    return "" if v is None else str(v).strip()


def parse_excel_rows(path: Path) -> dict[str, Any]:
    src_hash = store.sha256_file(path)
    wb = load_workbook(path, read_only=True, data_only=True)
    sheets_out = []
    for sn in wb.sheetnames:
        ws = wb[sn]
        rows_raw = []
        for i, row in enumerate(ws.iter_rows(values_only=True), 1):
            if i > 300:
                break
            vals = list(row)
            while vals and vals[-1] is None:
                vals.pop()
            if any(v is not None and str(v).strip() != "" for v in vals):
                rows_raw.append((i, vals))
            if len(rows_raw) >= 120:
                break
        if not rows_raw:
            continue
        # find header row with model/name or qty/price keywords within first 20 non-empty rows
        hdr_idx = None
        best_score = 0
        for hi, (rno, vals) in enumerate(rows_raw[:20]):
            joined = " ".join(_cell_str(v) for v in vals)
            score = 0
            for k in ("型号", "品名", "名称", "数量", "桶", "件", "规格", "单价", "金额", "品号", "产品"):
                if k in joined:
                    score += 1
            if score > best_score:
                best_score = score
                hdr_idx = hi
        if hdr_idx is None or best_score < 2:
            continue
        hdr_rno, hdr_vals = rows_raw[hdr_idx]
        headers = [_cell_str(v) or f"列{c+1}" for c, v in enumerate(hdr_vals)]
        col_map = {"model": None, "name": None, "qty": None, "spec": None, "kg": None, "price": None, "amount": None, "date": None}
        for ci, h in enumerate(headers):
            ht = re.sub(r"\s+", "", h)
            if col_map["model"] is None and ("型号" in ht or "品号" in ht):
                col_map["model"] = ci
            elif col_map["name"] is None and ("品名" in ht or "名称" in ht or "品名/规格" in ht):
                col_map["name"] = ci
            elif col_map["qty"] is None and ("数量" in ht or ht in ("件数", "桶数", "数")):
                col_map["qty"] = ci
            elif col_map["spec"] is None and "规格" in ht:
                col_map["spec"] = ci
            elif col_map["kg"] is None and ("KG" in ht.upper() or "公斤" in ht or "重量" in ht or "净重" in ht):
                col_map["kg"] = ci
            elif col_map["price"] is None and "单价" in ht:
                col_map["price"] = ci
            elif col_map["amount"] is None and ("金额" in ht or "货款" in ht):
                col_map["amount"] = ci
            elif col_map["date"] is None and "日期" in ht:
                col_map["date"] = ci
        records = []
        for rno, vals in rows_raw[hdr_idx + 1:]:
            first_txt = " ".join(_cell_str(v) for v in vals[:4])
            if not first_txt or any(w in first_txt for w in ("合计", "总计", "大写")):
                continue
            def gv(key):
                ci = col_map.get(key)
                return vals[ci] if ci is not None and ci < len(vals) else None
            rec = {
                "src_row": rno,
                "model": _cell_str(gv("model")),
                "name": _cell_str(gv("name")),
                "qty": gv("qty"), "spec": gv("spec"), "kg": gv("kg"),
                "price": gv("price"), "amount": gv("amount"),
                "date_raw": gv("date"),
                "raw_values": [_cell_str(v) if not isinstance(v, (int, float, dt.date, dt.datetime)) else (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v) for v in vals],
            }
            # coerce numeric
            for k in ("qty", "spec", "kg", "price", "amount"):
                v = rec[k]
                if isinstance(v, (int, float)):
                    rec[k] = float(v)
                elif isinstance(v, str):
                    m = re.search(r"-?\d+(?:\.\d+)?", v.replace(",", ""))
                    rec[k] = float(m.group(0)) if m else None
                else:
                    rec[k] = None
            if rec["qty"] is None and rec["kg"] is not None and rec["spec"]:
                rec["qty"] = round(rec["kg"] / rec["spec"], 4)
            if rec["kg"] is None and rec["qty"] is not None and rec["spec"] is not None:
                rec["kg"] = round(rec["qty"] * rec["spec"], 2)
            if rec["amount"] is None and rec["kg"] is not None and rec["price"] is not None:
                rec["amount"] = round(rec["kg"] * rec["price"], 2)
            if not (rec["model"] or rec["name"]):
                continue
            records.append(rec)
        if records or (col_map["model"] is not None or col_map["name"] is not None):
            sheets_out.append({
                "sheet": sn, "header_row": hdr_rno, "headers": headers, "col_map": col_map,
                "records": records,
            })
    wb.close()
    ok_hash = store.sha256_file(path) == src_hash
    return {"ok": ok_hash, "path": str(path), "sha256": src_hash, "sheets": sheets_out}


def export_draft_to_desktop(user_id: int, pending: dict[str, Any]) -> Path:
    """把只读解析草稿写到桌面输出目录，供微信发送封锁期间在本机查看和确认。"""
    out_dir = store.desktop_output_dir()
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = Path(str(pending.get("file_name") or "微信文件")).stem[:60]
    out_p = out_dir / f"微信收单草稿_{stem}_{ts}.xlsx"
    records = pending.get("records") or []
    wb = Workbook()
    ws = wb.active
    ws.title = "解析明细"
    ws.append(["原表行号", "型号", "名称", "数量", "规格", "KG", "单价", "金额", "原始列值"])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F4E78")
    for rec in records:
        ws.append([
            rec.get("src_row"), rec.get("model") or "", rec.get("name") or "",
            rec.get("qty"), rec.get("spec"), rec.get("kg"), rec.get("price"),
            rec.get("amount"), " | ".join(str(x) for x in (rec.get("raw_values") or [])),
        ])
    has_amt = any(r.get("amount") is not None for r in records)
    amt_sum = round(sum(float(r.get("amount") or 0) for r in records if r.get("amount") is not None), 2)
    ws.append(["合计", "", "", "", "", "", "", amt_sum if has_amt else None, ""])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for col, w in zip(("A", "B", "C", "D", "E", "F", "G", "H", "I"), (10, 18, 24, 10, 10, 10, 10, 12, 60)):
        ws.column_dimensions[col].width = w
    info = wb.create_sheet("处理说明")
    info.append(["项目", "内容"])
    for c in info[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F4E78")
    for k, v in [
        ("来源文件", pending.get("source_path") or ""),
        ("原文件sha256", pending.get("source_sha256") or ""),
        ("原文件改动校验", "只读读取，原文件未改动"),
        ("选用工作表", pending.get("sheet") or ""),
        ("表头行", pending.get("header_row")),
        ("有效明细行数", len(records)),
        ("金额合计", amt_sum if has_amt else ""),
        ("识别客户/别名", pending.get("unit_query") or ""),
        ("处理目标", pending.get("target_desc") or ""),
        ("当前状态", "待确认草稿（微信发送暂时封锁；请在本机桌面端回复「确认入账」后写入 Mod 台账副本）"),
        ("生成时间", dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    ]:
        info.append([k, "" if v is None else v])
    info.column_dimensions["A"].width = 18
    info.column_dimensions["B"].width = 76
    wb.save(out_p)
    wb.close()
    return out_p


def handle_inbound_files(
    user_id: int,
    base: str,
    files: Any,
    msg: str = "",
    *,
    from_wechat: bool = False,
) -> dict[str, Any]:
    paths, missing = resolve_files(user_id, base, files)
    if not paths and not missing:
        return {"ok": False, "reply": "没有收到可处理的文件列表。"}
    if not paths:
        dirs_txt = "、".join(str(d) for d in default_inbox_dirs(user_id, base)[:4])
        return {
            "ok": False,
            "reply": f"已收到文件消息，但在本机常见收件目录未找到文件：{'、'.join(missing)}。\n"
            f"已查找目录（只读）：{dirs_txt}。\n"
            "可以告诉我文件保存路径（回复「设置微信收件目录 /路径」添加查找目录），或直接把 Excel 拖到电脑后用完整路径发给我。",
        }

    results = []
    desktop_out_files: list[str] = []
    for p in paths[:5]:
        if p.suffix.lower() not in (".xlsx", ".xlsm"):
            results.append(f"文件「{p.name}」是 {p.suffix} 格式，当前环境支持直接解析 .xlsx（旧版 .xls 请另存为 .xlsx 后发我，未做任何改动）。")
            continue
        parsed = parse_excel_rows(p)
        if not parsed.get("ok"):
            results.append(f"文件「{p.name}」读取校验未通过。")
            continue
        if not parsed["sheets"]:
            results.append(f"文件「{p.name}」未识别到标准明细表头（型号/品名/数量/单价等列），未盲目入账；你可以告诉我用哪个 sheet 或哪一列。")
            continue
        sh = max(parsed["sheets"], key=lambda s: len(s["records"]))
        recs = sh["records"]
        if not recs:
            results.append(f"文件「{p.name}」的 sheet「{sh['sheet']}」表头在第 {sh['header_row']} 行，但表头下没有有效明细行。")
            continue

        # determine customer alias from msg, filename, or cells
        am_info = None
        for probe in (msg, p.name, p.stem):
            am_info = profiles.match_alias_in_text(user_id, probe or "")
            if am_info:
                break
        uq = am_info["query"] if am_info else (ingest.resolve_unit(user_id, p.stem.replace("26年", "").replace(".xlsx", "").replace("送货单", "").strip()) or "")
        is_mat = ("材料" in msg or "材料" in p.name or any(w in sh["headers"] for w in ("厂名", "供应商"))) and "送货单" not in p.name

        items_for_dn = []
        for r in recs:
            items_for_dn.append({
                "model": r["model"], "name": r["name"], "qty": r["qty"], "spec": r["spec"],
                "kg": r["kg"], "price": r["price"], "unit_name": "桶",
                "note": f"来自Excel {p.name} 行{r['src_row']}",
            })

        mode = "generic"
        target_desc = ""
        if uq and not is_mat and any(r["price"] is not None or r["kg"] is not None for r in recs):
            # try resolve customer workbook in source_dir
            found_u = ingest.find_unit_workbook(base, profiles.workbook_hint(user_id, uq) or uq)
            if found_u.get("ok"):
                mode = "customer"
                target_desc = f"客户「{found_u['stem']}」出货明细账 Mod 副本（sheet {found_u.get('dn_sheet')}）"
        elif is_mat:
            mode = "material_sheet"

        pending = {
            "kind": mode, "source_path": str(p), "source_sha256": parsed["sha256"],
            "file_name": p.name, "sheet": sh["sheet"], "header_row": sh["header_row"],
            "headers": sh["headers"], "records": recs, "unit_query": uq if mode == "customer" else "",
            "created_at": store.now(), "from_wechat": from_wechat,
        }
        store.set_kv(user_id, PENDING_KEY, pending)

        tot_amt = round(sum(float(r["amount"] or 0) for r in recs if r.get("amount") is not None), 2)
        has_amt = any(r.get("amount") is not None for r in recs)
        missing_price = sum(1 for r in recs if r.get("price") is None and not is_mat and mode == "customer")
        lines = [
            f"已收到并只读解析 Excel 文件 **{p.name}**（原文件 sha256 校验未改动：{parsed['ok']}）：",
            f"· 选用工作表「{sh['sheet']}」，表头在第 {sh['header_row']} 行，识别有效明细 **{len(recs)} 行**"
            + (f"，表内金额合计 **{store.fmt_money(tot_amt)} 元**" if has_amt else "") + "。",
            f"· 表头列：{' | '.join(sh['headers'][:10])}",
        ]
        for r in recs[:8]:
            price_s = f" 单价 {r['price']:g}" if r.get("price") is not None else ""
            spec_s = f" 规格 {r['spec']:g}" if r.get("spec") is not None else ""
            amt_s = f" 金额 {r['amount']:.2f}" if r.get("amount") is not None else ""
            lines.append(f"  - 行{r['src_row']}：{r['model'] or '-'} {r['name'] or ''} 数量 {r['qty'] if r['qty'] is not None else '-'}{spec_s}{price_s}{amt_s}".replace("  ", " ").strip())
        if len(recs) > 8:
            lines.append(f"  - …… 其余 {len(recs) - 8} 行已完整保存在待入账草稿中。")

        if mode == "customer":
            if missing_price:
                lines.append(f"· 目标：{target_desc}。注意：有 {missing_price} 行未读到单价，确认入账时未填单价的行会跳过并在结果里列出，绝不猜价。")
            else:
                lines.append(f"· 目标：{target_desc}（带单价 {len(recs)} 行全部可入台账）。")
        elif mode == "material_sheet":
            target_desc = "新建 Mod 副本《微信收单材料登记.xlsx》（按原表头与原始值逐行登记，并附来源文件行号）"
            pending["target_desc"] = target_desc
            store.set_kv(user_id, PENDING_KEY, pending)
            lines.append(f"· 目标：{target_desc}（不混入现有供应商结存公式，避免误配厂名）。")
        else:
            target_desc = "新建 Mod 副本《微信收单登记.xlsx》（原样登记所有列 + 来源行号 + 批次时间）"
            pending["target_desc"] = target_desc
            store.set_kv(user_id, PENDING_KEY, pending)
            lines.append(f"· 目标：{target_desc}。")
        pending["target_desc"] = target_desc
        store.set_kv(user_id, PENDING_KEY, pending)
        desktop_draft = None
        try:
            desktop_draft = export_draft_to_desktop(user_id, pending)
            pending["desktop_draft"] = str(desktop_draft)
            store.set_kv(user_id, PENDING_KEY, pending)
            desktop_out_files.append(str(desktop_draft))
            lines.append(f"· 已将只读解析草稿放到桌面：{desktop_draft}")
        except OSError as exc:
            lines.append(f"· 桌面草稿生成失败（未写入任何台账）：{exc}")
        lines.append("这是待入账草稿，尚未写入任何台账。核对无误回复 **「确认入账」**（或「确认文件入账」）写入 Mod 副本；回复「取消文件入账」放弃。")
        results.append("\n".join(lines))
        break  # handle one primary file per turn cleanly

    if len(paths) > 1:
        results.append(f"本次共收到 {len(paths)} 个文件，本次先处理第一个；其余可继续逐个发送或告诉我路径处理。")
    return {"ok": True, "reply": "\n".join(results), "intent": "inbound_file_draft", "desktop_files": desktop_out_files}


def confirm_inbound(user_id: int, base: str) -> dict[str, Any]:
    pend = store.get_kv(user_id, PENDING_KEY, None)
    if not pend:
        return {"ok": False, "reply": "当前没有待确认的文件入账草稿。请先发 Excel 文件或文件路径让我解析。"}
    src_p = Path(pend["source_path"])
    if not src_p.is_file():
        return {"ok": False, "reply": f"原文件已不在原路径：{src_p}，无法确认入账（草稿保留）。"}
    cur_hash = store.sha256_file(src_p)
    if cur_hash != pend["source_sha256"]:
        return {"ok": False, "reply": f"原文件「{pend['file_name']}」在解析后被外部修改过（sha256 变化），为防串单已停止确认。请重新发送文件生成新草稿。"}

    kind = pend["kind"]
    if kind == "customer":
        uq = pend["unit_query"]
        hint = profiles.workbook_hint(user_id, uq)
        found = ingest.find_unit_workbook(base, hint or uq)
        if not found.get("ok"):
            return {"ok": False, "reply": found.get("error") or "找不到客户工作簿"}
        writable = []
        skipped = []
        for r in pend["records"]:
            if r.get("price") is None:
                skipped.append(r["src_row"])
                continue
            qty = r.get("qty") if r.get("qty") is not None else 1.0
            spec = r.get("spec")
            kg = r.get("kg")
            if kg is None and spec is not None:
                kg = round(float(qty) * float(spec), 2)
            if kg is None:
                skipped.append(r["src_row"])
                continue
            writable.append({
                "model": r.get("model") or "", "name": r.get("name") or "", "qty": float(qty),
                "spec": spec, "kg": float(kg), "price": float(r["price"]),
                "amount": store.d2(float(kg) * float(r["price"])),
                "note": f"Excel:{pend['file_name']}行{r['src_row']}",
            })
        if not writable:
            return {"ok": False, "reply": f"草稿里没有既带单价又带数量/规格的完整行可写入（跳过行号：{skipped}）。未写入任何文件。"}
        am = profiles.alias_meta(user_id, uq)
        wx_no = f"WX-{dt.datetime.now().strftime('%m%d%H%M%S')}"
        res = billing._append_to_ledger_copy(user_id, str(found["path"]), found["stem"], wx_no, dt.date.today().isoformat(), writable, ledger_tag=(am or {}).get("ledger_tag"))
        if not res.get("ok"):
            return {"ok": False, "reply": f"写入台账副本失败（草稿已保留，未改动任何入账记录）：{res.get('error')}", "intent": "inbound_confirm_fail"}
        store.set_kv(user_id, PENDING_KEY, None)
        desktop_files = []
        try:
            desktop_files.append(str(store.copy_to_desktop(res["file"], prefix="已入账_")))
        except OSError:
            pass
        return {
            "ok": True, "reply": (
                f"已确认文件入账并写入 Mod 副本（桌面原工作簿未改动）：\n"
                f"· 来源文件：{pend['file_name']}（sheet「{pend['sheet']}」）\n"
                f"· 入账目标：{found['stem']} → 「{res['sheet']}」第 {res['rows'][0]}–{res['rows'][-1]} 行，共写入 {len(writable)} 行"
                + (f"；跳过缺单价/规格行源行号 {skipped}" if skipped else "") + "\n"
                f"· 写后回读一致：{res['readback_verified']}，桌面源文件 sha256 未变：{res['source_original_untouched']}\n"
                f"台账副本：{res['file']}"
                + (f"\n已放桌面：{desktop_files[0]}" if desktop_files else "")
            ),
            "files": [res["file"]], "desktop_files": desktop_files, "intent": "inbound_confirm_customer",
        }

    # generic / material_sheet -> clean Mod register workbook
    out_dir = store.data_root(user_id) / "ledger_copies"
    out_dir.mkdir(parents=True, exist_ok=True)
    fn_out = "微信收单材料登记.xlsx" if kind == "material_sheet" else "微信收单登记.xlsx"
    out_p = out_dir / fn_out
    if out_p.is_file():
        wb = load_workbook(out_p)
        ws = wb["收单明细"] if "收单明细" in wb.sheetnames else wb.active
    else:
        wb = Workbook()
        ws = wb.active
        ws.title = "收单明细"
        ws.append(["登记时间", "来源文件", "原表sheet", "原表行号", "型号", "名称", "数量", "规格", "KG", "单价", "金额", "原始列值汇总"])
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F4E78")
    start_r = (ws.max_row or 1) + 1
    amt_sum = 0.0
    for rec in pend["records"]:
        am = float(rec["amount"] or 0)
        amt_sum += am
        ws.append([
            store.now(), pend["file_name"], pend["sheet"], rec["src_row"], rec.get("model") or "", rec.get("name") or "",
            rec.get("qty"), rec.get("spec"), rec.get("kg"), rec.get("price"), am if rec.get("amount") is not None else None,
            " | ".join(str(x) for x in rec.get("raw_values", [])),
        ])
    for col, w in zip(("A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L"), (20, 28, 16, 10, 18, 24, 10, 10, 10, 10, 12, 60)):
        ws.column_dimensions[col].width = w
    wb.save(out_p)
    wb.close()
    chk = load_workbook(out_p, read_only=True, data_only=True)
    cws = chk["收单明细"]
    rb_rows = cws.max_row
    chk.close()
    rb_ok = rb_rows == start_r - 1 + len(pend["records"])
    src_ok = store.sha256_file(src_p) == cur_hash
    store.set_kv(user_id, PENDING_KEY, None)
    desktop_files = []
    try:
        desktop_files.append(str(store.copy_to_desktop(out_p, prefix="已入账_")))
    except OSError:
        pass
    return {
        "ok": True,
        "reply": (
            f"已确认文件入账，写入 Mod 登记副本（未改动原文件）：\n"
            f"· 文件：{out_p}\n"
            f"· 来源：{pend['file_name']} → 本次登记 {len(pend['records'])} 行（第 {start_r}–{rb_rows} 行），金额合计 {store.fmt_money(amt_sum)} 元\n"
            f"· 写后回读行数一致：{rb_ok}，原文件 sha256 未变：{src_ok}"
            + (f"\n已放桌面：{desktop_files[0]}" if desktop_files else "")
        ),
        "files": [str(out_p)], "desktop_files": desktop_files, "intent": "inbound_confirm_generic",
    }


def handle_chat(user_id: int, base: str, msg: str, sess: dict[str, Any]) -> dict[str, Any] | None:
    compact = msg.replace(" ", "")
    if compact in ("取消文件入账", "取消文件草稿", "取消收单"):
        if store.get_kv(user_id, PENDING_KEY, None):
            store.set_kv(user_id, PENDING_KEY, None)
            return {"reply": "已取消待确认的文件入账草稿（未写入任何台账）。", "intent": "inbound_cancel"}
        return None
    if compact in ("确认文件入账", "确认收单", "确认微信文件入账"):
        r = confirm_inbound(user_id, base)
        return {"reply": r["reply"], "intent": r.get("intent", "inbound_confirm"), "files": r.get("files") or []}
    if compact == "确认入账" and store.get_kv(user_id, PENDING_KEY, None) and not sess.get("last_order_no"):
        r = confirm_inbound(user_id, base)
        return {"reply": r["reply"], "intent": r.get("intent", "inbound_confirm"), "files": r.get("files") or []}

    # set inbox dir command
    m_dir = re.search(r"(?:设置微信收件目录|微信收件目录)\s*[:：]?\s*([^\s]+)", msg)
    if m_dir:
        d = Path(m_dir.group(1)).expanduser()
        if not d.is_dir():
            return {"reply": f"目录不存在：{d}（未保存设置）", "intent": "inbox_dir_fail"}
        cur = store.get_kv(user_id, "wechat_inbox_dirs", []) or []
        if str(d) not in cur:
            cur.append(str(d))
        store.set_kv(user_id, "wechat_inbox_dirs", cur)
        return {"reply": f"已保存微信收件查找目录（只读查找，不改动其中文件）：{d}", "intent": "inbox_dir_set"}

    # local .xlsx path in message + action verb
    m_path = re.search(r"(/[^\s，。；]+\.xlsx)", msg)
    if m_path and any(w in msg for w in ("入账", "收单", "入台账", "材料入库", "解析这个", "登记这个")):
        p = m_path.group(1)
        if Path(p).is_file():
            r = handle_inbound_files(user_id, base, [p], msg)
            return r
    return None
