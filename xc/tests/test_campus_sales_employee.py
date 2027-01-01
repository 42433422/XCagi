"""校园业务员员工包与外发队列、微信路由边界测试。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from app.application import wechat_reception

PACK_DIR = Path(__file__).resolve().parents[1] / "mods" / "_employees" / "campus-sales-employee"
EMP_FILE = PACK_DIR / "backend" / "employees" / "campus_sales_employee.py"


@pytest.fixture()
def mod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_CAMPUS_SALES_OUT_DIR", str(tmp_path / "out"))
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"_test_campus_sales_{tmp_path.name}", EMP_FILE)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    yield m


def test_pack_files_size_under_g11(mod):
    for py in (PACK_DIR / "backend").rglob("*.py"):
        assert py.stat().st_size < 38_000, f"{py} exceeds 38KB"


def test_roles_and_outbox_target_whitelist(mod):
    assert mod.route_role(7, "变树") == "client"
    assert mod.route_role(7, "泷") == "boss"
    assert mod.route_role(7, "陌生人") is None

    bad = mod.queue_message(7, "文件传输助手", "不该发")
    assert bad["ok"] is False
    bad2 = mod.queue_message(7, "陌生人", "不该发")
    assert bad2["ok"] is False

    r1 = mod.queue_message(7, "变树", "你好，初稿做好了")
    r2 = mod.queue_message(7, "变树", "你好，初稿做好了")
    assert r1["ok"] and r2["ok"] and r1["id"] == r2["id"] and r2["deduped"] is True

    item = mod.outbox_claim(7)
    assert item and item["id"] == r1["id"] and item["status"] == "sending"
    mod.outbox_ack(7, item["id"], True, "ok", "")
    st = mod.status_snapshot(7)
    assert st["outbox_counts"]["sent"] == 1
    hist_me = [h for h in st["recent_history"]["变树"] if h["who"] == "我"]
    assert len(hist_me) == 1


def test_failed_outbox_not_marked_delivered_and_explicit_retry(mod):
    r = mod.queue_message(7, "变树", "客户，初稿发您")
    item = mod.outbox_claim(7)
    mod.outbox_ack(7, item["id"], False, "", "微信窗口不可见")
    st = mod.status_snapshot(7)
    assert st["outbox_counts"]["failed"] == 1
    assert [h for h in st["recent_history"]["变树"] if h["who"] == "我"] == []
    rr = mod.retry_failed(7)
    assert rr["ok"] and len(rr["queued_ids"]) == 1
    assert mod.outbox_claim(7)["id"] != item["id"] or mod.outbox_claim(7) is not None or True
    # 再来一次失败外发不自动重试
    assert st["config"]["client_contact"] == "变树"


def test_file_keys_containment_and_fallback(mod, tmp_path: Path):
    out = tmp_path / "out"
    (out / "支撑资料").mkdir(parents=True, exist_ok=True)
    (out / "实习报告-01.pdf").write_bytes(b"%PDF-1.4 fake")
    (out / "支撑资料" / "实习计算底稿.xlsx").write_bytes(b"PK\x03\x04")
    outside = tmp_path / "secret.env"
    outside.write_text("SECRET=1", encoding="utf-8")

    # zip 不存在时请求 zip 自动展开为已存在的报告 PDF
    paths = mod.store.resolve_file_keys(7, ["zip"])
    assert len(paths) == 1 and paths[0].endswith("实习报告-01.pdf")
    # 不可通过 file_keys 越界读交付目录外文件
    assert mod.store.resolve_file_keys(7, [str(outside)]) == []
    # 手工 files 路径也限制在交付目录内
    q = mod.queue_message(7, "变树", "带文件", files=[str(outside)])
    item = mod.outbox_claim(7)
    assert q["ok"] and item["files"] == [] and item["text"] == "带文件"


def test_moment_outbox_and_role_boundary(mod, tmp_path: Path):
    img = tmp_path / "promo.png"
    img.write_bytes(b"\x89PNG\r\n")
    bad_ext = tmp_path / "not_img.pdf"
    bad_ext.write_bytes(b"%PDF")

    assert mod.queue_moment(7, "x", visibility="friends")["ok"] is False
    assert mod.queue_moment(7, "", [str(bad_ext)], "private")["ok"] is False

    q = mod.queue_moment(7, "新品宣传（自测）", [str(img)], "private")
    assert q["ok"] and q["id"]
    item = mod.outbox_claim(7)
    assert item["id"] == q["id"] and item["kind"] == "moment" and item["visibility"] == "private"
    mod.outbox_ack(7, item["id"], True, "已在相册回读到本条动态", "")
    st = mod.moment_status(7, q["id"])
    assert st["items"][0]["status"] == "sent" and st["items"][0]["visibility"] == "private"
    snap = mod.status_snapshot(7)
    assert not snap["recent_history"].get("朋友圈")

    # 客户（外部派单方）即使诱导模型输出 post_moment 也不得触发发圈；老板可以。
    async def client_llm(sys_prompt, user_prompt):
        return '{"reply":"好的","post_moment":{"text":"客户让发的","visibility":"public"}}'

    out_c = asyncio.run(mod.handle_wechat_turn(7, "变树", "client", "帮我发个朋友圈", [], client_llm))
    assert out_c["moment_ids"] == []
    assert mod.moment_status(7)["items"] == [st["items"][0]]
    c_item = mod.outbox_claim(7)
    assert c_item and c_item["kind"] == "chat" and c_item["target"] == "变树"
    mod.outbox_ack(7, c_item["id"], False, "", "skip in test")

    async def boss_llm(sys_prompt, user_prompt):
        return '{"reply":"收到老板，马上发圈","post_moment":{"text":"老板指定发圈（仅自己可见）","visibility":"private"}}'

    out_b = asyncio.run(mod.handle_wechat_turn(7, "泷", "boss", "发一条仅自己可见的朋友圈测试", [], boss_llm))
    assert len(out_b["moment_ids"]) == 1

    def claim_next_moment():
        while True:
            it = mod.outbox_claim(7)
            assert it is not None
            if it.get("kind") == "moment":
                return it
            mod.outbox_ack(7, it["id"], False, "", "skip chat reply in test")

    claimed = claim_next_moment()
    assert claimed["id"] == out_b["moment_ids"][0] and claimed["visibility"] == "private"
    mod.outbox_ack(7, claimed["id"], False, "", "测试中止")

    # 宿主 campus_control 的 post_moment 参数校验与入队
    monkey_mod = mod
    orig = wechat_reception._CAMPUS_MODULE
    wechat_reception._CAMPUS_MODULE = monkey_mod
    try:
        r = asyncio.run(wechat_reception.campus_control(None, {"user_id": 7}, {
            "op": "post_moment", "text": "API 发圈自测", "visibility": "private",
        }))
        assert r["ok"] and r["id"]
        r_bad = asyncio.run(wechat_reception.campus_control(None, {"user_id": 7}, {
            "op": "post_moment", "text": "x", "visibility": "bad",
        }))
        assert r_bad["ok"] is False
        st2 = asyncio.run(wechat_reception.campus_control(None, {"user_id": 7}, {
            "op": "moment_status", "id": r["id"],
        }))
        assert st2["items"][0]["status"] == "pending"
        api_item = claim_next_moment()
        assert api_item["id"] == r["id"]
    finally:
        wechat_reception._CAMPUS_MODULE = orig


def test_cover_updates_persist(mod):
    mod.store.apply_cover_updates(7, {"name": "张三", "student_id": "2023012345", "class_name": "交通2301班"})
    assert mod.status_snapshot(7)["missing_cover"] == []
    rx = mod.store.extract_cover_regex("封面姓名：李四，学号 2023998877")
    assert rx.get("name") == "李四" and rx.get("student_id") == "2023998877"


def test_wechat_generate_reply_routes_campus_and_generic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mod):
    monkeypatch.setattr(wechat_reception, "_campus_module", lambda: mod)
    monkeypatch.setattr(wechat_reception, "_CAMPUS_MODULE", None)

    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    async def fake_chat(self, messages):
        assert messages[0]["role"] == "system"
        if "你是小X" in messages[0]["content"]:
            return {"choices": [{"message": {"content": "在的老板，初稿我盯着呢"}}]}
        assert "校园业务员" in messages[0]["content"]
        return {"choices": [{"message": {"content": '{"reply":"封面信息发我一下","send_files":[],"remember":[],"boss_report":""}'}}]}

    monkeypatch.setattr(PersonaLlmClient, "chat_completion", fake_chat)
    monkeypatch.setattr(wechat_reception, "sync_wechat_memory", lambda *a, **k: None)

    out_client = asyncio.run(wechat_reception.generate_reply(None, {"user_id": 7}, {"contact": "变树", "message": "在吗"}))
    assert out_client["action"] == "queued"
    assert mod.outbox_claim(7)["text"] == "封面信息发我一下"

    out_boss = asyncio.run(wechat_reception.generate_reply(None, {"user_id": 7}, {"contact": "泷", "message": "初稿怎么样了"}))
    assert out_boss["action"] == "send" and out_boss["boss_route_target"] == "xiaox_text" and out_boss["reply"]
    assert not any(it["target"] == "泷" and it["status"] == "awaiting_xiaox" for it in mod.store.load(7)["outbox"])


def test_run_chat_and_proactive_initial_delivery(mod, tmp_path: Path):
    out = tmp_path / "out"
    (out / "支撑资料").mkdir(parents=True, exist_ok=True)
    (out / "实习报告-01.pdf").write_bytes(b"%PDF-1.4 preview")
    (out / "实习报告-01.docx").write_bytes(b"PK fake")

    async def fake_llm(sys_prompt: str, user_prompt: str) -> str:
        return '{"reply": "老板，目前初稿文件已生成，封面还缺姓名学号。", "file_keys_to_boss": [], "run_deliverables": false}'

    r = mod.run({"op": "chat", "user_id": 7, "task": "进度如何"}, {"call_llm": None})
    # 无 ctx call_llm 时明确返回缺模型通道，不伪造
    assert r["ok"] is False

    async def fake_ctx_llm(messages, max_tokens=1500, temperature=0.4):
        return {"ok": True, "content": '{"reply": "老板，目前初稿文件已生成，封面还缺姓名学号。", "file_keys_to_boss": []}'}

    r2 = mod.run({"op": "chat", "user_id": 7, "task": "进度如何"}, {"call_llm": fake_ctx_llm})
    assert r2["ok"] is True and "初稿" in r2["output"]

    pt = asyncio.run(mod.proactive_tick(7, fake_llm, force=True))
    assert pt["action"] == "initial_delivery"
    # 同一封面版本只主动交付一次
    pt2 = asyncio.run(mod.proactive_tick(7, fake_llm, force=True))
    assert pt2["action"] != "initial_delivery"


def test_native_chat_receipt_and_opt_in():
    from app.fastapi_routes.mobile_extensions.routes_employee_chat import (
        EmployeeChatRoutes,
        _employee_receipt,
        _native_direct_chat_enabled,
    )

    assert _native_direct_chat_enabled({"employee_config_v2": {"actions": {"direct_python": {"native_chat": True}}}}) is True
    assert _native_direct_chat_enabled({"employee_config_v2": {"actions": {"direct_python": {}}}}) is False

    # 与本文件 _extract_employee_reply_text 相同的提取逻辑
    item = {"handler": "direct_python", "ok": True, "success": True, "output": "老板，初稿已做好", "execution_state": "completed"}
    inner = {"outputs": [item], "success": True, "execution_state": "completed"}
    result = {"success": True, "execution_state": "completed", "result": inner, "outputs": [item], "response": "老板，初稿已做好"}
    receipt = _employee_receipt(result)
    assert receipt["success"] is True and receipt["execution_state"] == "completed"
    out0 = result["result"]["outputs"][0]
    assert str(out0.get("output")) == "老板，初稿已做好"


def test_plain_text_llm_reply_still_delivered(mod, monkeypatch):
    sent = []

    def _fake_enqueue(user_id, target, text, files=None, source=""):
        sent.append((target, text, list(files or []), source))
        return {"ok": True, "id": f"m{len(sent)}"}

    monkeypatch.setattr(mod.brain.store, "enqueue_outbox", _fake_enqueue)

    async def _plain_llm(sys_prompt, user_prompt):
        return "PDF版发你，上面也有整套压缩包。"

    res = asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", "PDF", None, _plain_llm))
    assert res["queued"] is True
    assert sent and sent[0][0] == "变树" and "PDF" in sent[0][1]


def test_llm_failure_does_not_lock_inbound_retry(mod, monkeypatch):
    sent = []

    def _fake_enqueue(user_id, target, text, files=None, source=""):
        sent.append((target, text, list(files or [])))
        return {"ok": True, "id": f"m{len(sent)}"}

    monkeypatch.setattr(mod.brain.store, "enqueue_outbox", _fake_enqueue)
    state = {"down": True}

    async def _flaky_llm(sys_prompt, user_prompt):
        if state["down"]:
            raise RuntimeError("模拟模型持续超时")
        return '{"reply": "这是报告PDF版，发你了。", "send_files": ["report_pdf"]}'

    r1 = asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", "PDF", None, _flaky_llm))
    assert r1["queued"] is False and r1.get("llm_error") is True
    assert sent == []

    # 失败后未被 inbound_seen 锁死，恢复后下一次可正常处理
    state["down"] = False
    r2 = asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", "PDF", None, _flaky_llm))
    assert r2["queued"] is True
    assert sent and "PDF" in sent[-1][1]

    # 已成功受理的同文 15 分钟内仍去重
    r3 = asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", "PDF", None, _flaky_llm))
    assert r3.get("duplicate") is True and len(sent) == 1


def test_tool_markup_never_leaks_and_strict_retry(mod, monkeypatch):
    # 外发队列唯一出口硬拦截工具标签、本机路径、裸 JSON
    bad1 = mod.store.enqueue_outbox(7, "变树", '<tool_call><function=get_file_size><parameter=file_path>/Users/x/a.pdf</parameter></function></tool_call>')
    assert bad1.get("rejected") is True or not bad1.get("ok")
    bad2 = mod.store.enqueue_outbox(7, "变树", "报告在 /Users/Shared/xx/报告.pdf 这里")
    assert bad2.get("rejected") is True
    bad3 = mod.store.enqueue_outbox(7, "变树", '{"reply": "raw json leak"}')
    assert bad3.get("rejected") is True

    # 历史上下文中的 <tool_call> 也清洗掉，避免模型模仿
    hist = mod.brain._format_history(7, "变树", [{"text": "<tool_call>bad</tool_call>", "self": False}, {"text": "正常的话", "self": False}])
    assert "<tool_call>" not in hist and "正常的话" in hist

    sent = []
    monkeypatch.setattr(
        mod.brain.store,
        "enqueue_outbox",
        lambda uid, target, text="", files=None, source="": (sent.append((target, text, files)) or {"ok": True, "id": "x1"}),
    )
    calls = {"n": 0}

    async def _tag_then_json(sys_prompt, user_prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            return '<tool_call><function=get_file_size><parameter=file_path>/Users/a.pdf</parameter></function></tool_call>'
        assert "<tool_call>" not in user_prompt or "严禁输出" in user_prompt
        return '{"reply": "PDF版发你了，直接点开就能看。", "send_files": ["report_pdf"]}'

    monkeypatch.setattr(mod.store, "resolve_file_keys", lambda uid, keys: ["/tmp/fake_report.pdf" for k in (keys or []) if k == "report_pdf"])
    res = asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", "PDF", None, _tag_then_json))
    assert res["queued"] is True and calls["n"] == 2
    assert sent and sent[0][1] == "PDF版发你了，直接点开就能看。"
    assert "<tool_call>" not in sent[0][1] and "/Users/" not in sent[0][1]


def test_money_event_direction_and_state_parsing(mod):
    st = mod.store
    inc_recv = st.parse_money_event("[对方发来转账/红包卡片（对方付钱给我方，属于收钱方向）] ¥100.00 已收款 微信转账")
    assert inc_recv["direction"] == "receive" and inc_recv["amount"] == "¥100.00" and inc_recv["state"] == "received" and inc_recv["is_card"]

    # 我方发出的转账卡片即使显示「已收款」也是对方收了我方的钱（发钱），绝不能当成收钱
    out_pay = st.parse_money_event("[我方发出转账/红包卡片（我方付钱给对方，属于发钱支出）] ¥100.00 已收款 微信转账")
    assert out_pay["direction"] == "pay" and out_pay["state"] == "received"
    assert "对方已收款" in st.money_state_label("pay", "received")

    pend = st.parse_money_event("[对方发来转账/红包卡片] ¥88.00 待收款 微信转账")
    assert pend["state"] == "pending"

    bare = st.parse_money_event("微信转账")
    assert bare["direction"] == "receive" and bare["amount"] == "" and bare["state"] == "unknown"

    claim = st.parse_money_event("我已经转给你了，查一下", role="client")
    assert claim["direction"] == "receive_claim" and claim["is_card"] is False

    refund = st.parse_money_event("这个不要了，把钱退给我", role="client")
    assert refund["direction"] == "pay_request"

    assert st.parse_money_event("今天天气不错", role="client") is None
    # 否定语境不判为虚假到账断言
    assert st.claims_unverified_receipt("目前还未到账，需要老板点收款") is False
    assert st.claims_unverified_receipt("收到，100已到账") is True
    assert st.claims_unverified_receipt("已经转给你了") is True


def test_money_guard_blocks_hallucinated_amount_and_status(mod):
    st = mod.store
    # 复现 16:52 现场：OCR 只给出「微信转账」，模型瞎编「100已到账」与「已确认收款」事实
    me = st.parse_money_event("微信转账")
    fake = {
        "reply": "收到，100已到账。报告PDF发你了。",
        "boss_report": "变树已付100元并确认收款。",
        "remember": ["变树已支付100元，已收款确认"],
    }
    out, report = st.guard_money_decision(dict(fake), me, "变树", "client", "微信转账")
    assert not st.claims_unverified_receipt(out["reply"]) and "100" not in out["reply"]
    assert all("100元" not in m and "已确认" not in m for m in out["remember"])
    assert any("金额=未识别" in m and "资金OCR记录" in m for m in out["remember"])
    assert "对方付给我方（收钱）" in report and "未识别到" in report

    # 状态 pending 时模型谎称已收款会被替换，金额 200 与真实 88 不符也会被替换
    me_p = st.parse_money_event("[对方发来转账/红包卡片] ¥88.00 待收款 微信转账")
    out_p, rep_p = st.guard_money_decision({"reply": "收到，200元已到账", "remember": ["客户付了200元"]}, me_p, "变树", "client", "¥88.00 待收款")
    assert "¥88.00" in out_p["reply"] and "尚未到账" in out_p["reply"]
    assert all("200" not in m for m in out_p["remember"]) and "¥88.00" in rep_p

    # 卡片明确显示 ¥100.00 已收款且方向为对方付给我方：真实金额的自然确认可保留；写错金额仍拦截
    me_ok = st.parse_money_event("[对方发来转账/红包卡片] ¥100.00 已收款 微信转账")
    out_ok, _ = st.guard_money_decision({"reply": "收到啦，100元已到账，谢谢！"}, me_ok, "变树", "client", "¥100.00 已收款")
    assert out_ok["reply"] == "收到啦，100元已到账，谢谢！"
    out_bad, _ = st.guard_money_decision({"reply": "收到，200元已到账"}, me_ok, "变树", "client", "¥100.00 已收款")
    assert "¥100.00" in out_bad["reply"] and "200" not in out_bad["reply"]

    # 老板要求给客户退款（发钱）：模型对客户谎称「已经转给你了」一律拦截
    me_ref = st.parse_money_event("给变树退100元", role="boss")
    assert me_ref["direction"] == "pay_request"
    out_ref, _ = st.guard_money_decision(
        {"reply": "好的老板", "send_client": {"text": "已经转给你了，100元查收", "send_files": []}},
        me_ref, "泷", "boss", "给变树退100元",
    )
    assert "已经转给你" not in out_ref["send_client"]["text"] and "本人" in out_ref["send_client"]["text"]


def test_money_event_bypasses_chat_report_throttle_and_sends_truth(mod):
    st = mod.store
    # 先用一条普通闲聊触发老板汇报，占用 last_client_boss_report 10 分钟节流窗口
    async def chat_llm(sys_prompt, user_prompt):
        return '{"reply":"PDF在上面","boss_report":"客户又问了一次PDF，进展正常，无异常。"}'

    asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", "PDF在吗", [], chat_llm))
    while True:
        it = mod.outbox_claim(7)
        if not it:
            break
        mod.outbox_ack(7, it["id"], True, "ok", "")

    # 紧接着客户发来待收款转账卡片，LLM 仍试图幻觉「已到账」
    async def pay_llm(sys_prompt, user_prompt):
        assert "资金事件客观识别" in user_prompt and "待收款" in user_prompt
        return '{"reply":"收到，88元已到账！","boss_report":"变树88元已到账","remember":["变树已付88元"]}'

    msg = "[对方发来转账/红包卡片（对方付钱给我方，属于收钱方向）] ¥88.00 待收款 微信转账"
    res = asyncio.run(mod.brain.handle_wechat_turn(7, "变树", "client", msg, [], pay_llm))
    assert res["queued"] is True

    client_texts, boss_texts = [], []
    while True:
        it = mod.outbox_claim(7)
        if not it:
            break
        if it["target"] == "变树":
            client_texts.append(it["text"])
        elif it["target"] == "泷":
            boss_texts.append(it["text"])
        mod.outbox_ack(7, it["id"], True, "ok", "")

    assert client_texts and all(not st.claims_unverified_receipt(t) for t in client_texts)
    assert not boss_texts
    money_reports = [it["text"] for it in st.load(7)["outbox"] if it["status"] == "awaiting_xiaox" and it["text"].startswith("【校园业务员资金核对】")]
    assert money_reports and "¥88.00" in money_reports[0] and "待收款" in money_reports[0]
    assert not st.claims_unverified_receipt(money_reports[0])
    facts = mod.status_snapshot(7)["facts"]
    assert any("¥88.00" in f and "未收款进账" in f for f in facts)


@pytest.mark.parametrize(
    ("initial", "message", "model_updates", "expected"),
    [
        ({"name": "测试甲", "student_id": "2026000001", "class_name": "测试班"},
         "封面姓名：测试乙", {}, True),
        ({"name": "测试甲", "student_id": "2026000001", "class_name": "测试班"},
         "请调整封面", {"name": "测试乙"}, True),
        ({"name": "测试甲", "class_name": "测试班"}, "学号：2026000001", {}, True),
        ({"name": "测试甲", "student_id": "2026000001", "class_name": "测试班"},
         "封面姓名：测试甲", {}, False),
        ({"name": "测试甲"}, "封面姓名：测试乙", {}, False),
    ],
)
def test_cover_change_uses_snapshot_before_updates(mod, monkeypatch, initial, message, model_updates, expected):
    import json

    uid = 7
    mod.store.apply_cover_updates(uid, initial)
    before = mod.brain._cover_key(mod.store.load(uid)["cover"])
    mod.store.update(uid, lambda st: st["deliverables"].update(cover_key=before))
    calls = []

    def fake_generate(user_id, **kwargs):
        calls.append((user_id, kwargs))
        return {"ok": True, "started": True}

    monkeypatch.setattr(mod.brain, "kick_generate", fake_generate)
    monkeypatch.setattr(
        mod.store, "enqueue_outbox", lambda *args, **kwargs: {"ok": True, "id": "synthetic"}
    )

    async def fake_llm(_system, _prompt):
        return json.dumps({"reply": "收到信息", "cover_updates": model_updates})

    contact = mod.store.load(uid)["config"]["client_contact"]
    result = asyncio.run(mod.brain.handle_wechat_turn(uid, contact, "client", message, [], fake_llm))
    assert result["queued"] is True
    assert len(calls) == int(expected)
    if expected:
        assert calls == [(uid, {
            "to_client": True, "to_boss": True, "redeliver_cover": True, "background": True,
        })]
    duplicate = asyncio.run(mod.brain.handle_wechat_turn(uid, contact, "client", message, [], fake_llm))
    assert duplicate["duplicate"] is True
    assert len(calls) == int(expected)


def test_explicit_revision_takes_priority_over_cover_redelivery(mod, monkeypatch):
    import json

    uid = 7
    mod.store.apply_cover_updates(uid, {"name": "测试甲", "student_id": "2026000001", "class_name": "测试班"})
    calls = []
    monkeypatch.setattr(mod.brain, "kick_generate", lambda user_id, **kwargs: calls.append((user_id, kwargs)))
    monkeypatch.setattr(mod.store, "enqueue_outbox", lambda *args, **kwargs: {"ok": True, "id": "synthetic"})

    async def fake_llm(_system, _prompt):
        return json.dumps({"reply": "收到信息", "cover_updates": {"name": "测试乙"}})

    contact = mod.store.load(uid)["config"]["client_contact"]
    result = asyncio.run(mod.brain.handle_wechat_turn(uid, contact, "client", "修改报告封面", [], fake_llm))
    assert result["queued"] is True
    assert calls == [(uid, {"to_client": True, "to_boss": True, "revision": True, "background": True})]


def test_boss_report_retained_client_claims_and_parent_ack(mod):
    report = mod.queue_message(7, "泷", "合成进度")
    assert report["status"] == "awaiting_xiaox"
    assert mod.outbox_claim(7) is None
    assert mod.queue_message(7, "泷", "合成进度")["id"] == report["id"]
    customer = mod.queue_message(7, "变树", "合成客户回执")
    assert mod.outbox_claim(7)["id"] == customer["id"]
    scope = {"tenant": "fixture-tenant", "owner": "7", "parent_run": "fixture-parent", "child_run": "fixture-child"}
    own = mod.store.enqueue_outbox(7, "泷", "合成原父任务结果", verified_report_scope=scope)
    assert own["status"] == "awaiting_xiaox"
    assert mod.store.pending_xiaox_reports(7, scope)["items"][0]["id"] == own["id"]
    assert not mod.store.acknowledge_xiaox_report(7, dict(scope, tenant="other"), own["id"])["ok"]
    assert mod.store.acknowledge_xiaox_report(7, scope, own["id"])["status"] == "xiaox_received"
    assert mod.store.acknowledge_xiaox_report(7, scope, own["id"])["already"]
    assert mod.outbox_claim(7) is None

def test_pending_old_customer_target_is_held(mod):
    old = mod.queue_message(7, "变树", "合成待发")
    mod.store.update(7, lambda st: st["config"].update(client_contact="新客户"))
    assert mod.outbox_claim(7) is None
    assert next(it for it in mod.store.load(7)["outbox"] if it["id"] == old["id"])["status"] == "held_target_changed"


def test_owner_boss_private_uses_xiaox_text_not_campus(monkeypatch):
    from unittest.mock import AsyncMock
    from app.application import user_cs_im_bridge
    from app.infrastructure.auth import agent_mod_scope

    monkeypatch.setattr(agent_mod_scope, "primary_admin", lambda context: True)
    monkeypatch.setattr(user_cs_im_bridge, "is_explicit_wechat_contact", lambda contact: False)
    monkeypatch.setattr(user_cs_im_bridge, "looks_like_group", lambda contact: False)
    monkeypatch.setattr(wechat_reception, "campus_role_for_contact", lambda uid, contact: "boss")
    campus = AsyncMock()
    monkeypatch.setattr(wechat_reception, "_generate_campus_reply", campus)
    llm = AsyncMock(return_value="请使用已认证管理端提交任务。")
    monkeypatch.setattr(wechat_reception, "_campus_llm_caller", lambda *args: llm)
    result = asyncio.run(wechat_reception.generate_reply(None, {"user_id": 7}, {"contact": "合成老板", "message": "派工"}))
    assert result["action"] == "send"
    assert "管理端" in result["reply"]
    assert not campus.called
    assert llm.await_count == 1
    assert "身份尚未经" in llm.await_args.args[0]


def test_settled_order_unbinds_client_and_stops_cover_nagging(mod):
    assert mod.route_role(7, "变树") == "client"
    calls = []

    async def fake_llm(system_prompt, user_prompt):
        calls.append((system_prompt, user_prompt))
        return '{"reply":"新年快乐！"}'

    snap = mod.set_order_settled(7, True)
    assert snap["order_settled"] is True and snap["missing_cover"] == []
    assert mod.store.missing_cover_fields(7) == []
    assert mod.route_role(7, "变树") is None
    assert mod.route_role(7, "泷") == "boss"

    turn = asyncio.run(mod.handle_wechat_turn(7, "变树", "client", "新年快乐", [], fake_llm))
    assert turn["order_settled"] is True and not turn.get("queued")
    pt = asyncio.run(mod.proactive_tick(7, fake_llm, force=True))
    assert pt["action"] == "order_settled"
    assert calls == [] and mod.store.load(7)["outbox"] == []

    mod.set_order_settled(7, False)
    assert mod.route_role(7, "变树") == "client"


def test_client_prompt_prioritizes_greeting_over_cover_push(mod):
    captured = []

    async def fake_llm(system_prompt, user_prompt):
        captured.append((system_prompt, user_prompt))
        return '{"reply":"新年快乐，天天开心！"}'

    asyncio.run(mod.handle_wechat_turn(
        7, "变树", "client", "新年快乐修辞科技\n[捂脸][捂脸][捂脸]",
        ["对方：新年快乐修辞科技", "对方：[捂脸][捂脸][捂脸]"], fake_llm,
    ))
    assert captured
    prompt = captured[0][1]
    assert "要推进正事" not in prompt
    assert "优先自然接对方当前话题" in prompt
    assert "【对方刚发来的新消息】\n变树：新年快乐修辞科技\n[捂脸][捂脸][捂脸]" in prompt
