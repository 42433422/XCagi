"""五星花定制会计补齐视频全工作流的回归测试（隔离 XCAGI_DATA_DIR，不改桌面原件、不真实打印）。"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import os
import re
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook
from PIL import Image

from app.application import user_cs_im_bridge, wechat_reception

PACK_DIR = Path(__file__).resolve().parent.parent / "mods" / "_employees" / "wuxinghua-accountant"
ENTRY_PY = PACK_DIR / "backend" / "employees" / "wuxinghua_accountant.py"
DESKTOP_BIZ = Path("/Users/a4243342/Desktop/2026.10月综合系列")
HXM_BOOK = DESKTOP_BIZ / "26年出货单打印" / "侯雪梅.xlsx"
MAT_BOOK = DESKTOP_BIZ / "26年材料总表.xlsx"

HAS_DESKTOP = HXM_BOOK.is_file() and (DESKTOP_BIZ / "26年出货单打印" / "迎扬李总.xlsx").is_file()


def _load_entry():
    spec = importlib.util.spec_from_file_location("_test_wuxinghua_gaps_entry", ENTRY_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def pack(monkeypatch, tmp_path):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "mod_data"))
    monkeypatch.setenv("WUXINGHUA_DESKTOP_OUT_DIR", str(tmp_path / "desktop_out"))
    (tmp_path / "mod_data").mkdir()
    return _load_entry()


def _sha(p: Path) -> str:
    from wuxinghua_acct import store

    return store.sha256_file(str(p))


def _make_synthetic_customer(tmp_path: Path, stem: str = "测试客户", sheet_tag: str = "测试客户") -> Path:
    p = tmp_path / f"{stem}.xlsx"
    wb = Workbook()
    ws_dn = wb.active
    ws_dn.title = stem[:20]
    ws_dn.merge_cells("A1:J1")
    ws_dn["A1"] = "成都国圣工业有限公司（五星花）送货单"
    ws_dn.merge_cells("A2:J2")
    ws_dn["A2"] = f"购货单位（乙方）:{stem}家私    联系人：王总   日期：2026年10月1日   订单编号：26-0100058A"
    for col in ("A3:C3", "A4:C4"):
        ws_dn.merge_cells(col)
    ws_dn["A3"], ws_dn["D3"], ws_dn["E3"], ws_dn["F3"], ws_dn["G3"], ws_dn["H3"], ws_dn["I3"], ws_dn["J3"] = (
        "产品型号", "产品名称", "数量/件", "规格/KG", "数量/KG", "单价/元", "金额/元", "备注",
    )
    ws_dn["E14"] = 0
    ws_dn["D15"], ws_dn["I15"] = "大 写 人 民 币", 0

    ws_q = wb.create_sheet("报价")
    ws_q.append(["2026年报价"])
    ws_q.append(["型号", "名称", "规格", "单价"])
    ws_q.append(["M001", "PU哑光米白色漆", 25, 17])

    ws_l = wb.create_sheet("26年出货")
    for r in [
        ["厂名", "日期", "订单编号", "型号", None, "名称", "数量/件", "规格/KG", "数量/KG", "单价", "金额"],
        [sheet_tag, dt.date(2026, 10, 27), 58, "M001", None, "PU哑光米白色漆", 2, 25, 50, 17, 850],
        [sheet_tag, dt.date(2026, 10, 27), 58, "M002", None, "PU哑光浅灰色漆", 1, 26, 26, 17, 442],
    ]:
        ws_l.append(r)
    wb.save(str(p))
    wb.close()
    return p


# ---------------------------------------------------------------------------
# Pure unit tests (run everywhere including CI)
# ---------------------------------------------------------------------------


def test_profiles_alias_and_order_number_rules(pack):
    from wuxinghua_acct import profiles

    m_jhw = profiles.match_alias_in_text(1, "金汉武家私送货单：...")
    assert m_jhw and m_jhw["stem"] == "侯雪梅" and m_jhw["ledger_tag"] == "金汉武" and m_jhw["buyer"] == "金汉武家私"
    m_yy = profiles.match_alias_in_text(1, "迎扬电视墙家私开单")
    assert m_yy and m_yy["stem"] == "迎扬李总" and m_yy["ledger_tag"] == "迎扬"

    assert profiles.format_order_no(2026, 12, 90) == "26-01200090A"
    assert profiles.format_order_no(2026, 10, 58) == "26-01000058A"
    cases = [
        ("26-01200090A", 2026, 12, 90),
        ("26-01000058A", 2026, 10, 58),
        ("26-0100059A", 2026, 10, 59),
        ("26-1000068A", 2026, 10, 68),
        ("25-0800049A", 2025, 8, 49),
    ]
    for s, yy, mm, exp in cases:
        assert profiles.parse_order_seq(s, yy, mm) == exp, s
    assert profiles.parse_order_seq("26-01000058A", 2026, 12) is None


def test_order_parse_multi_row_buckets_and_line_edits(pack):
    from wuxinghua_acct.order_parse import _parse_items_regex, parse_line_edits

    items = _parse_items_regex(
        "迎扬电视墙 260-2（门色）PU亮光浅灰色漆1桶、260-3（底板）PU亮光深香槟色漆1桶，RXS525 PU亮光固化剂2桶 单价17"
    )
    assert len(items) == 3
    assert [it["qty"] for it in items] == [1, 1, 2]
    assert all(it.get("unit_name") == "桶" for it in items)
    assert all(it.get("price") == 17 for it in items)

    edits = dict(((i, f), v) for i, f, v in parse_line_edits("第1行规格22，第2行规格24，第3行规格20"))
    assert edits == {(1, "spec"): 22.0, (2, "spec"): 24.0, (3, "spec"): 20.0}


def test_ledger_copy_repeated_appends_survive_formula_cache_clear(pack, tmp_path):
    """openpyxl 保存副本会清掉公式缓存，第 2、3 次增量写副本仍必须准确定位末行追加且不碰原文件。"""
    from wuxinghua_acct import billing

    src = _make_synthetic_customer(tmp_path, "测试客户", "测试客户")
    src_sha = _sha(src)
    uid = 101
    for i in range(1, 4):
        res = billing._append_to_ledger_copy(
            uid, str(src), "测试客户", f"TEST-{i}", "2026-12-28",
            [{"model": "M001", "name": "PU哑光米白色漆", "qty": 1, "spec": 25, "kg": 25, "price": 17, "amount": 425, "note": f"批次{i}"}],
            ledger_tag="测试客户",
        )
        assert res["ok"] is True and res["readback_verified"] is True and res["source_original_untouched"] is True
        assert res["rows"] == [3 + i]
    wb = load_workbook(res["file"], data_only=True)
    ws = wb["26年出货"]
    assert ws.cell(4, 3).value == "TEST-1" and ws.cell(5, 3).value == "TEST-2" and ws.cell(6, 3).value == "TEST-3"
    wb.close()
    assert _sha(src) == src_sha


def test_billing_order_mode_legacy_vs_video(pack, tmp_path):
    from wuxinghua_acct import billing

    src = _make_synthetic_customer(tmp_path)
    uid = 102
    raw = [{"model": "M001", "qty": 1, "spec": 25, "price": 17}]
    r_legacy = billing.create_delivery(uid, str(tmp_path), "测试客户", raw, order_date="2026-12-28", confirm=False, order_mode="legacy")
    assert r_legacy["ok"] and r_legacy["order_no"] == "20261228-001"
    r_video1 = billing.create_delivery(uid, str(tmp_path), "测试客户", raw, order_date="2026-12-28", confirm=False, order_mode="video")
    r_video2 = billing.create_delivery(uid, str(tmp_path), "测试客户", raw, order_date="2026-12-28", confirm=False, order_mode="video")
    assert r_video1["order_no"] == "26-01200001A" and r_video2["order_no"] == "26-01200002A"


def test_label_generation_layout_params_and_never_auto_prints(pack, monkeypatch, tmp_path):
    from wuxinghua_acct import label_svc

    calls = []

    def _forbid_lp(cmd, *a, **kw):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd and cmd[0] == "lp":
            raise AssertionError("不允许在未确认时执行 lp 打印")

    monkeypatch.setattr(label_svc.subprocess, "run", _forbid_lp)
    uid = 103
    specs = [
        {"model": "JW09-3（非凡）", "name": "PU哑光米白色漆", "net_weight": 25, "prod_date": "2026-12-28"},
        {"model": "260-2", "name": "PU亮光浅灰色漆", "net_weight": 22, "prod_date": "2026-12-28"},
    ]
    res = label_svc.generate_labels(uid, str(tmp_path), specs, confirmed_print=False)
    assert res["ok"] is True and not [c for c in calls if isinstance(c, list) and c and Path(str(c[0])).name == "lp"]
    for p in res["pngs"]:
        with Image.open(p) as im:
            assert im.size == (1033, 709)
    pdf_bytes = Path(res["combined_pdf"]).read_bytes()
    m_mb = re.search(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]", pdf_bytes)
    assert m_mb is not None
    assert abs(float(m_mb.group(1)) - 248.0315) < 0.1 and abs(float(m_mb.group(2)) - 170.0787) < 0.1
    wb = load_workbook(res["xlsx"])
    ws = wb["标签数据"]
    assert ws.max_column == 25 and ws.max_row == len(specs) + 1
    wb.close()

    # natural-language label parser
    s1 = label_svc.parse_labels_from_message(uid, str(tmp_path), "做一张 JW09-3（非凡） PU哑光米白色漆 配比1:0.5:0.2 净重25KG 的标签", {})
    assert len(s1) == 1 and s1[0]["ratio"] == "1:0.5:0.2" and s1[0]["net_weight"] == 25.0
    s2 = label_svc.parse_labels_from_message(uid, str(tmp_path), "帮我做个标签，货号CY-12:主色，名称PU哑光浅灰色漆，净重26KG，检验员02", {})
    assert len(s2) == 1 and s2[0]["huohao"] == "CY-12:主色" and s2[0]["name"] == "PU哑光浅灰色漆" and s2[0]["inspector"] == "02"
    s3 = label_svc.parse_labels_from_message(uid, str(tmp_path), "做两张标签：JW09-3（非凡）PU哑光米白色漆 净重25KG，260-2 PU亮光浅灰色漆 净重22KG", {})
    assert len(s3) == 2

    # print command with zero configured printers must report not printed and never call lp
    monkeypatch.setattr(label_svc, "list_printers", lambda: {"lp_available": True, "lp_path": "/usr/bin/lp", "printers": [], "default": None, "lpstat_raw": ""})
    pr = label_svc.print_labels([res["combined_pdf"]])
    assert pr["printed"] is False and not any(isinstance(c, list) and c and c[0] == "lp" for c in calls)


async def test_wechat_bridge_files_passthrough_and_skip_unbound(pack, monkeypatch, tmp_path):
    from wuxinghua_acct import store

    emp = pack
    uid = 104
    store.set_kv(uid, "wechat_bindings", ["五星花老板"])

    # synthetic incoming Excel file
    xp = tmp_path / "老板发来的订单.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "订单"
    ws.append(["型号", "品名", "数量", "规格", "单价"])
    ws.append(["M001", "测试面漆", 2, 25, 16])
    wb.save(str(xp))
    wb.close()
    orig_sha = store.sha256_file(xp)

    monkeypatch.setattr(wechat_reception, "_wechat_bridge_modules", lambda: [emp])
    monkeypatch.setattr(wechat_reception, "campus_role_for_contact", lambda uid_, c: None)
    monkeypatch.setattr(wechat_reception, "_campus_llm_caller", lambda *a, **kw: None)
    monkeypatch.setattr(user_cs_im_bridge, "is_explicit_wechat_contact", lambda c: False)

    async def _forbid_cs(*a, **kw):
        raise AssertionError("未匹配桥接包绑定联系人的纯文件消息不应落入客服/LLM兜底")

    monkeypatch.setattr(user_cs_im_bridge, "reply_wechat", _forbid_cs)

    desk = Path(os.environ["WUXINGHUA_DESKTOP_OUT_DIR"])
    out = await wechat_reception.generate_reply(
        None, {"user_id": uid}, {"contact": "五星花老板", "message": "", "files": [{"path": str(xp), "name": xp.name}]}
    )
    assert out["action"] == "skip", out
    drafts = list(desk.glob("微信收单草稿_*.xlsx"))
    assert drafts, "读取微信文件后应在桌面生成只读解析草稿"
    wbd = load_workbook(drafts[0], data_only=True)
    assert "解析明细" in wbd.sheetnames and "处理说明" in wbd.sheetnames
    wbd.close()

    # confirm file posting via WeChat text message (still silent: no WeChat send, output on desktop)
    conf = await wechat_reception.generate_reply(
        None, {"user_id": uid}, {"contact": "五星花老板", "message": "确认入账"}
    )
    assert conf["action"] == "skip", conf

    # unbound contact with pure file message must skip without calling customer-service LLM
    out_unbound = await wechat_reception.generate_reply(
        None, {"user_id": uid}, {"contact": "陌生客户甲", "message": "", "files": [{"path": str(xp)}]}
    )
    assert out_unbound["action"] == "skip"

    # confirm_inbound wrote register copy on desktop, but NOTHING enqueued to WeChat outbox
    from wuxinghua_acct import store as _st

    with _st.closing_connect(uid) as conn:
        rows = conn.execute("SELECT target, text FROM outbox").fetchall()
    assert len(rows) == 0, "微信发送封锁期间不得写入外发队列"
    reg = store.data_root(uid) / "ledger_copies" / "微信收单登记.xlsx"
    assert reg.is_file(), "确认入账后应生成微信收单登记 Mod 副本"
    assert list(desk.glob("已入账_微信收单登记*.xlsx")) or (desk / "已入账_微信收单登记.xlsx").is_file()
    wbr = load_workbook(reg, data_only=True)
    wsr = wbr.active
    vals = [wsr.cell(wsr.max_row, c).value for c in range(1, 12)]
    wbr.close()
    assert "M001" in vals and any(isinstance(v, (int, float)) and abs(v - 800.0) < 0.01 for v in vals)
    assert list(desk.glob("微信来件处理回执*.txt"))
    assert store.sha256_file(xp) == orig_sha


# ---------------------------------------------------------------------------
# Real desktop workbook verification (local only; never modifies source files)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_DESKTOP, reason="桌面 2026.10月综合系列 测试文件不在本机")
def test_video_jhw_and_yy_full_orders_edit_and_confirm(pack):
    emp = pack
    uid = 201
    base = str(DESKTOP_BIZ)
    jhw_sha_before = _sha(HXM_BOOK)
    yy_book = DESKTOP_BIZ / "26年出货单打印" / "迎扬李总.xlsx"
    yy_sha_before = _sha(yy_book)

    emp.run({"op": "import_sources", "source_dir": base, "user_id": uid}, {"user_id": uid})

    def chat(msg, sk="video_flow"):
        return emp.run({"op": "chat", "message": msg, "user_id": uid, "session_key": sk}, {"user_id": uid})

    assert chat("设置单号起始 90")["intent"] == "order_seq_start"
    r1 = chat("金汉武家私送货单：JW09-3（非凡）PU哑光米白色漆2桶，CY-12：主色 PU哑光浅灰色漆1桶，单价17，日期2026年12月28日")
    assert r1["intent"] == "create_delivery" and "26-01200090A" in r1["reply"] and "1,292.00" in r1["reply"]
    assert "未入账" in r1["reply"] and "金汉武家私" in r1["reply"] and "张总" in r1["reply"]

    e1 = chat("第1行规格25，第2行规格26")
    assert "26-01200090A" in e1["reply"] and "1,292.00" in e1["reply"] and "未入账" in e1["reply"]

    c1 = chat("确认入账")
    assert c1["intent"] == "confirm_order" and "26-01200090A" in c1["reply"]

    r2 = chat("迎扬电视墙 260-2（门色）PU亮光浅灰色漆1桶、260-3（底板）PU亮光深香槟色漆1桶、RXS525 PU亮光固化剂2桶 单价17，2026年12月29日")
    assert "26-01200091A" in r2["reply"] and "迎扬电视墙家私" in r2["reply"] and "李总" in r2["reply"]

    e2 = chat("第1行规格22，第2行规格24，第3行规格20")
    assert "26-01200091A" in e2["reply"] and "1,462.00" in e2["reply"] and "壹仟肆佰陆拾贰元整" in e2["reply"]

    c2 = chat("确认入账")
    assert c2["intent"] == "confirm_order" and "26-01200091A" in c2["reply"]

    from wuxinghua_acct import ingest as _ing
    from wuxinghua_acct import store

    dn_y = Path(store.data_root(uid) / "deliveries" / "迎扬李总_送货单_26-01200091A.xlsx")
    wb = load_workbook(dn_y, data_only=False)
    ws = wb[_ing.find_dn_sheet(wb)]
    a2 = str(ws["A2"].value or "")
    assert "迎扬电视墙家私" in a2 and "李总" in a2 and "2026年12月29日" in a2 and "26-01200091A" in a2
    assert ws["E4"].value == 1 and "桶" in str(ws["E4"].number_format)
    # find sum_qty row (14)
    assert ws["E14"].value == 4
    vals_i = [ws.cell(r, 9).value for r in range(12, 19)]
    assert any(isinstance(v, (int, float)) and abs(v - 1462.0) < 0.01 for v in vals_i)
    vals_str = [str(ws.cell(r, c).value or "") for r in range(13, 18) for c in (1, 4)]
    assert any("壹仟肆佰陆拾贰元整" in s for s in vals_str)
    wb.close()

    # ledger Mod copies carry alias tag / amounts; original desktop files untouched
    lc_jhw = store.data_root(uid) / "ledger_copies" / "侯雪梅.xlsx"
    lc_yy = store.data_root(uid) / "ledger_copies" / "迎扬李总.xlsx"
    w1 = load_workbook(lc_jhw, data_only=True)
    s1 = w1["26年出货"]
    jhw_hits = [s1.cell(r, 12).value for r in range(1, s1.max_row + 1) if s1.cell(r, 3).value == "26-01200090A"]
    w1.close()
    assert jhw_hits == [850, 442]

    w2 = load_workbook(lc_yy, data_only=True)
    s2 = w2["2026年出货"]
    yy_amts = [s2.cell(r, 11).value for r in range(1, s2.max_row + 1) if s2.cell(r, 2).value == "26-01200091A"]
    w2.close()
    assert sum(yy_amts) == pytest.approx(1462.0)

    assert _sha(HXM_BOOK) == jhw_sha_before and _sha(yy_book) == yy_sha_before

    # label generation & wechat outbox from the confirmed order
    lbl = chat("按刚才的单做标签")
    assert lbl["intent"] == "label_generate" and len([f for f in lbl["files"] if f.endswith(".png")]) == 3
    send = chat("把标签发给 文件传输助手")
    assert send["intent"] == "label_wechat_send_blocked"
    with store.closing_connect(uid) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM outbox WHERE target='文件传输助手'").fetchone()[0]
    assert cnt == 0
    desk = Path(os.environ["WUXINGHUA_DESKTOP_OUT_DIR"])
    assert len(list(desk.glob("*.png"))) >= 3


@pytest.mark.skipif(not HAS_DESKTOP, reason="桌面 2026.10月综合系列 测试文件不在本机")
def test_discount_sheet_90pct_fold_and_source_untouched(pack):
    from wuxinghua_acct import discount_sheet

    uid = 202
    src_sha = _sha(HXM_BOOK)
    base_r = discount_sheet.generate_discount_summary(uid, str(DESKTOP_BIZ), entries=[])
    assert base_r.get("ok") is True and base_r.get("readback_verified") is True and base_r.get("source_original_untouched") is True
    assert base_r["top_total"] == pytest.approx(61600.35)

    r = discount_sheet.generate_discount_summary(
        uid, str(DESKTOP_BIZ),
        entries=[
            {"unit": "金汉武", "amount": 1292, "paid": 0, "date": "2026-12-28", "order_no": "26-01200090A", "note": "视频原单"},
            {"unit": "名品", "amount": 255, "no_discount": 10, "paid": 0, "date": "2026-12-28", "order_no": "测试", "note": "90%折点"},
        ],
    )
    assert r.get("ok") is True and r.get("readback_verified") is True and r.get("source_original_untouched") is True
    assert len(r["added"]) == 2
    by_recv = sorted(x["recv"] for x in r["added"])
    assert by_recv == pytest.approx([239.5, 1162.8])
    assert r["top_total"] == pytest.approx(61600.35 + 1162.8 + 239.5)

    wb = load_workbook(r["file"], data_only=True)
    assert "折点应收汇总" in wb.sheetnames
    ws = wb["26年回款"]
    for item in r["added"]:
        row_vals = [ws.cell(item["row"], c).value for c in range(1, ws.max_column + 1)]
        assert any(isinstance(v, (int, float)) and abs(v - item["recv"]) < 0.01 for v in row_vals)
    wb.close()
    assert _sha(HXM_BOOK) == src_sha


@pytest.mark.skipif(not MAT_BOOK.is_file(), reason="桌面材料总表不在本机")
def test_material_closed_loop_repeated_increment_and_balance(pack):
    from wuxinghua_acct import materials_svc

    uid = 203
    base = str(DESKTOP_BIZ)
    src_sha = _sha(MAT_BOOK)
    sess: dict = {}

    bal0 = materials_svc.query_supplier(base, uid, "方鑫")["detail_balance"]

    d1 = materials_svc.handle_chat(uid, base, "方鑫材料入库：FX-988 5桶×220KG 单价8.9", sess)
    assert d1 and "9,790.00" in d1["reply"] and "尚未写入" in d1["reply"]
    assert materials_svc.query_supplier(base, uid, "方鑫")["detail_balance"] == pytest.approx(bal0)

    c1 = materials_svc.handle_chat(uid, base, "确认材料入账", sess)
    assert c1 and "确认入账" in c1["reply"] and "写后回读一致=True" in c1["reply"] and "sha256 未变=True" in c1["reply"]
    assert materials_svc.query_supplier(base, uid, "方鑫")["detail_balance"] == pytest.approx(bal0 + 9790.0)

    p1 = materials_svc.handle_chat(uid, base, "付方鑫材料款 20000 元", sess)
    assert p1 and "20,000.00" in p1["reply"] and "尚未写入" in p1["reply"]
    c2 = materials_svc.handle_chat(uid, base, "确认材料入账", sess)
    assert c2 and "确认入账" in c2["reply"] and "写后回读一致=True" in c2["reply"]
    assert materials_svc.query_supplier(base, uid, "方鑫")["detail_balance"] == pytest.approx(bal0 + 9790.0 - 20000.0)
    assert _sha(MAT_BOOK) == src_sha


def test_outbox_claim_blocked_even_for_existing_pending(pack):
    from wuxinghua_acct import outbox_svc

    uid = 107
    outbox_svc.set_send_blocked(uid, False)
    q = outbox_svc.enqueue(uid, "目标", "hi", [])
    assert q.get("ok") is True
    rid = q["id"]
    outbox_svc.set_send_blocked(uid, True)
    assert outbox_svc.is_send_blocked(uid) is True
    assert outbox_svc.enqueue(uid, "目标", "x", []).get("blocked") is True
    assert outbox_svc.outbox_claim(uid) is None
    outbox_svc.set_send_blocked(uid, False)
    claimed = outbox_svc.outbox_claim(uid)
    assert claimed and claimed["id"] == rid


def test_stale_session_draft_pointer_does_not_block_next_confirm(pack, tmp_path, monkeypatch):
    """同一会话前一张草稿已确认（last_draft_order_no 指向已确认旧单）后，再开新草稿必须能「确认入账」新单。"""
    from wuxinghua_acct import store

    sub = tmp_path / "26年出货单打印"
    sub.mkdir()
    src = _make_synthetic_customer(sub, "侯雪梅", "金汉武")
    src_sha = _sha(src)
    uid = 105
    store.set_kv(uid, "source_dir", str(tmp_path))

    r1 = pack.run({"op": "chat", "message": "给侯雪梅开一张送货单：M001 1件×25KG 单价17", "user_id": uid, "session_key": "default"}, {"user_id": uid})
    assert r1["intent"] == "delivery_draft"
    old_no = r1["reply"].split("单号 **", 1)[1].split("**", 1)[0]
    c1 = pack.run({"op": "chat", "message": "确认入账", "user_id": uid, "session_key": "default"}, {"user_id": uid})
    assert c1["intent"] == "confirm_order" and old_no in c1["reply"]

    r2 = pack.run({"op": "chat", "message": "金汉武送货单：M001 2桶 单价17，2026年12月28日", "user_id": uid, "session_key": "default"}, {"user_id": uid})
    assert r2["intent"] == "create_delivery" and "未入账" in r2["reply"]
    new_no = r2["reply"].split("订单编号：", 1)[1].split("（", 1)[0].strip()
    assert new_no != old_no

    c2 = pack.run({"op": "chat", "message": "确认入账", "user_id": uid, "session_key": "default"}, {"user_id": uid})
    assert c2["intent"] == "confirm_order" and new_no in c2["reply"] and "没有找到待确认" not in c2["reply"]
    assert _sha(src) == src_sha
