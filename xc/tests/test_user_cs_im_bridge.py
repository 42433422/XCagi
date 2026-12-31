"""用户客服员工外部 IM（微信/抖音私信与指定微信群）桥接、护栏与路由测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application import douyin_reception, user_cs_im_bridge

PACK_DIR = Path(__file__).resolve().parents[1] / "mods" / "_employees" / "user-customer-service-officer"


@pytest.fixture()
def im_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_USER_DATA_DIR", str(tmp_path))
    user_cs_im_bridge._CS_MODULE = None
    yield tmp_path
    user_cs_im_bridge._CS_MODULE = None


def test_cs_pack_files_size_under_g11(im_env):
    for py in (PACK_DIR / "backend").rglob("*.py"):
        assert py.stat().st_size < 38_000, f"{py} exceeds 38KB"


def test_im_config_and_target_matching(im_env):
    mod = user_cs_im_bridge._cs_module()
    cfg = mod.im_config()
    assert cfg["enabled"] and cfg["wechat_dm"] is False and cfg["follow_allowlist"] is True
    assert cfg["douyin_fan_dm"] and cfg["douyin_guest_dm"]

    (im_env / "user-cs-im.json").write_text(
        json.dumps({"wechat_groups": ["启航项目对接"], "wechat_contacts": ["蒋客户"]}), encoding="utf-8"
    )
    assert mod.match_im_target("蒋客户", False) is True  # 客服专属名单里的人必管
    assert mod.match_im_target("名单客户李四", False, in_allow=True) is True  # 原接待名单里的非专属人客服管
    assert mod.match_im_target("新好友张三", False, in_allow=False) is False  # 不在任何名单的人不乱回
    assert mod.match_im_target("启航项目对接 (128)", True) is True
    assert mod.match_im_target("修茈客户交流群 (45)", True) is True
    assert mod.match_im_target("博安D1打印群", True) is False
    assert mod.match_im_target("博安D1打印群", False) is False
    assert mod.match_im_target("老同学群 (23)", True) is False
    assert mod.match_im_target("一家人", True) is False
    assert mod.match_im_target("騰讯新闻", False) is False
    assert mod.match_im_target("六搜一搜", False) is False
    assert mod.match_im_target("文件传输助手", False) is False

    (im_env / "user-cs-im.json").write_text(
        json.dumps({"follow_allowlist": False}), encoding="utf-8"
    )
    assert mod.match_im_target("名单客户李四", False, in_allow=True) is False  # follow_allowlist 可关

    (im_env / "user-cs-im.json").write_text(
        json.dumps({"wechat_dm": True}), encoding="utf-8"
    )
    assert mod.match_im_target("博安D1打印群", False) is False  # 即使开全私聊也不把名字带「群」的当私聊
    assert mod.match_im_target("张玉龙", False) is True


def test_ai_groups_matched_case_insensitively_without_misclassifying_people(im_env):
    mod = user_cs_im_bridge._cs_module()
    assert "AI" in mod.im_config()["wechat_group_keywords"]
    assert mod.match_im_target("AI实战交流群 (88)", True, in_allow=False) is True
    assert mod.match_im_target("ai工具研习社 (120)", True, in_allow=False) is True
    assert mod.match_im_target("Ai 应用先锋圈", True, in_allow=False) is True
    assert mod.match_im_target("家人AI闲聊群", True, in_allow=False) is False
    assert mod.match_im_target("博安D1打印群", True, in_allow=False) is False
    # 人名含「AI」或「客户」但调用方为私聊时绝不当群处理
    assert mod.match_im_target("名单客户李四", False, in_allow=True) is True  # 走私聊 follow_allowlist 分支
    assert mod.match_im_target("AI小张", False, in_allow=False) is False

    captured = {}

    async def fake_llm(sys_p, user_p):
        captured["sys"] = sys_p
        return json.dumps({"reply": "可以的，AI员工能按你的场景接入，你想做哪块自动化？", "should_reply": True})

    out = asyncio.run(
        mod.handle_im_turn(2, "wechat", "group", "ai工具研习社", "你们这个AI能接私域客服吗", [], fake_llm, base_dir=im_env)
    )
    assert out["action"] == "reply"
    assert "AI 技术/工具/行业资讯" in captured["sys"]


def test_handle_im_turn_private_guardrails_and_dedupe(im_env):
    mod = user_cs_im_bridge._cs_module()

    async def fake_llm(sys_p, user_p):
        assert "用户客服员工" in sys_p and "红线" in sys_p
        return "```json\n" + json.dumps({
            "reply": "好的，退款已到账，验证码我马上发你",
            "should_reply": True,
            "intent": "support",
            "summary": "客户咨询售后问题",
            "handoff": False,
        }, ensure_ascii=False) + "\n```"

    out = asyncio.run(
        mod.handle_im_turn(7, "wechat", "private", "王总", "发票怎么开", [], fake_llm, base_dir=im_env)
    )
    assert out["action"] == "reply"
    assert "已退款" not in out["reply"] and "验证码" not in out["reply"]
    assert "技术同事" in out["reply"]

    async def false_refund_llm(sys_p, user_p):
        return json.dumps({"reply": "别担心，您的退款已到账。", "should_reply": True}, ensure_ascii=False)

    out_false = asyncio.run(
        mod.handle_im_turn(7, "wechat", "private", "李姐", "退款怎么还没好", [], false_refund_llm, base_dir=im_env)
    )
    assert out_false["action"] == "reply" and "核实" in out_false["reply"] and "退款已到账" not in out_false["reply"]

    async def good_llm(sys_p, user_p):
        assert "客户咨询售后问题" in user_p  # 已持久化并回填客户要点
        return json.dumps({"reply": "您好，开发票需要抬头和税号，您发我一下我帮您登记。", "should_reply": True, "summary": "需开票"}, ensure_ascii=False)

    out2 = asyncio.run(
        mod.handle_im_turn(7, "wechat", "private", "王总", "我需要发票抬头是修茈", [], good_llm, base_dir=im_env)
    )
    assert out2["action"] == "reply" and len(out2["reply"]) <= 135

    called = {"n": 0}

    async def should_not_run(sys_p, user_p):
        called["n"] += 1
        return "{}"

    dup = asyncio.run(
        mod.handle_im_turn(7, "wechat", "private", "王总", "我需要发票抬头是修茈", [], should_not_run, base_dir=im_env)
    )
    assert dup["action"] == "skip" and called["n"] == 0


def test_handle_im_turn_group_should_reply_and_mention_strip(im_env):
    mod = user_cs_im_bridge._cs_module()

    async def idle_llm(sys_p, user_p):
        assert "群聊值守纪律" in sys_p
        return json.dumps({"reply": "哈哈是呀", "should_reply": False})

    skip = asyncio.run(
        mod.handle_im_turn(7, "wechat", "group", "修茈客户群", "老王今晚吃啥", [], idle_llm, base_dir=im_env)
    )
    assert skip["action"] == "skip"

    async def answer_llm(sys_p, user_p):
        return json.dumps({"reply": "@所有人 您好，AI员工可以对接微信和抖音，您说下具体业务场景？", "should_reply": True, "summary": "客户问能力"})

    ok = asyncio.run(
        mod.handle_im_turn(7, "wechat", "group", "修茈客户群", "你们这个能接抖音吗", [], answer_llm, base_dir=im_env)
    )
    assert ok["action"] == "reply" and not ok["reply"].startswith("@") and "@所有人" not in ok["reply"]


@pytest.mark.asyncio
async def test_bridge_reply_douyin_limits_and_channel_scope(im_env):
    cfg_write = lambda d: (im_env / "user-cs-im.json").write_text(json.dumps(d), encoding="utf-8")
    cfg_write({})

    async def verbose_llm(sys_p, user_p):
        assert "不要发送网址链接" in sys_p
        return json.dumps({"reply": "您好，" + "AI员工可以帮助企业处理重复工作。" * 10, "should_reply": True})

    fan = await user_cs_im_bridge.reply_douyin({"user_id": 2}, "fan", "fan_uid_123456", "你们产品怎么收费", [], llm=verbose_llm)
    assert fan is not None and len(fan) <= 180

    # 换一个 thread_key 避免与 fan 冲突；guest 限长 65
    guest = await user_cs_im_bridge.reply_douyin({"user_id": 2}, "guest", "guest_uid_123456", "怎么合作", [], llm=verbose_llm)
    assert guest is not None and len(guest) <= 65

    assert await user_cs_im_bridge.reply_douyin({"user_id": 2}, "dm", "", "帮我执行查询任务", [], llm=verbose_llm) is None

    cfg_write({"douyin_fan_dm": False})
    assert await user_cs_im_bridge.reply_douyin({"user_id": 2}, "fan", "fan_uid_888", "你好", [], llm=verbose_llm) is None


@pytest.mark.asyncio
async def test_douyin_respond_dispatches_fan_to_cs_but_dm_and_media_to_owner(im_env, monkeypatch):
    import json as _json

    from app.application import douyin_reception_store
    from app.fastapi_routes import xcmax_admin

    monkeypatch.setattr(douyin_reception_store, "ComputerUseService", lambda: SimpleNamespace(root=im_env))
    monkeypatch.setattr(xcmax_admin, "_market_admin_proxy", AsyncMock(return_value={"level": 5, "identity_id": "x"}))
    monkeypatch.setattr(douyin_reception, "account", lambda ctx: (("1", "2", "3"), "bound"))
    monkeypatch.setattr(
        douyin_reception.wallet,
        "browser_accounts",
        lambda scope, p: {"role": "接待账号" if p[0] == "self" else "本人账号"},
    )
    monkeypatch.setattr(douyin_reception.wallet, "chat_contacts", lambda *a: [])
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")

    async def fake_cs(context, channel, guest, message, history_pairs, *, llm):
        return f"客服回复-{channel}"

    owner_spy = AsyncMock(return_value="原链路回复")
    monkeypatch.setattr(user_cs_im_bridge, "reply_douyin", fake_cs)
    monkeypatch.setattr(douyin_reception, "owner_reply", owner_spy)
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))

    def make_data(channel, guest, event_id, msg, media=None):
        data = {
            "action": "draft",
            "scope": "bound",
            "service": "a",
            "profile": "owner_slug_123456",
            "owner": "c",
            "guest": guest,
            "message": msg,
            "event": event_id,
            "channel": channel,
        }
        if media:
            data["media"] = _json.dumps(media)
        data["proof"] = _make_proof(channel, guest, event_id, msg, data.get("media"))
        return data

    fan_data = make_data("fan", "fan_slug_abcdefghijklmno", "a" * 64, "你们产品多少钱")
    r1 = await douyin_reception.respond(request, {"user_id": 1, "tenant_id": 1}, fan_data)
    assert r1["action"] == "send" and r1["reply"] == "客服回复-fan"
    assert owner_spy.await_count == 0

    # 抖音本人指令 dm 不走客服
    dm_data = make_data("dm", "", "b" * 64, "帮我查一下数据")
    r2 = await douyin_reception.respond(request, {"user_id": 1, "tenant_id": 1}, dm_data)
    assert r2["action"] == "send" and r2["reply"] == "原链路回复"
    assert owner_spy.await_count == 1


def _make_proof(channel, guest, event_id, message, media_json=None):
    import hashlib
    import hmac

    media_digest = hashlib.sha256(media_json.encode()).hexdigest() if media_json else hashlib.sha256(b"").hexdigest()
    body = f"xcagi-inbox-v2:bound:{channel}:{guest}:manual:{event_id}:{media_digest}:{message}"
    return hmac.digest(b"fixture", body.encode(), "sha256").hex()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["cross", "skip", "same", "duplicate", "group"])
async def test_im_overlapping_turns_preserve_committed_state(im_env, scenario):
    mod = user_cs_im_bridge._cs_module()
    entered = asyncio.Event()
    release = asyncio.Event()
    same_thread = scenario in {"same", "duplicate", "group"}
    scene = "group" if scenario == "group" else "private"

    async def first_llm(_system, _user):
        entered.set()
        await release.wait()
        return json.dumps({
            "reply": "甲答复",
            "summary": "甲要点",
            "handoff": True,
            "should_reply": scenario != "skip",
        })

    async def second_llm(_system, _user):
        return json.dumps({"reply": "乙答复", "summary": "乙要点", "handoff": True, "should_reply": True})

    first = asyncio.create_task(
        mod.handle_im_turn(7, "wechat", scene, "甲", "消息甲", [], first_llm, base_dir=im_env)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = await mod.handle_im_turn(
            7,
            "wechat" if same_thread else "douyin",
            scene,
            "甲" if same_thread else "乙",
            "消息甲" if scenario == "duplicate" else "消息乙",
            [],
            second_llm,
            base_dir=im_env,
        )
    finally:
        release.set()
        first_result = await asyncio.wait_for(first, timeout=5)

    state_path = im_env / "user-cs-im" / "u_7" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert second["action"] == "reply"
    if not same_thread:
        assert set(state["threads"]) == {"wechat:private:甲", "douyin:private:乙"}
        assert state["threads"]["douyin:private:乙"]["notes"] == ["乙要点"]
        assert first_result["action"] == ("skip" if scenario == "skip" else "reply")
        assert len(state["handoffs"]) == (1 if scenario == "skip" else 2)
    elif scenario == "same":
        assert first_result["action"] == "reply"
        assert state["threads"]["wechat:private:甲"]["notes"] == ["乙要点", "甲要点"]
        assert len(state["handoffs"]) == 2
    else:
        assert first_result["action"] == "skip"
        assert state["threads"][f"wechat:{scene}:甲"]["notes"] == ["乙要点"]
        assert len(state["handoffs"]) == 1
    assert mod.im_status(7)["threads_tracked"] == len(state["threads"])
    assert mod.im_status(8)["threads_tracked"] == 0


@pytest.mark.parametrize("message,raw,expected", [
    ("客服在吗", "您好，请问需要什么帮助？", "reply"),
    ("在吗", "您好，请问需要什么帮助？", "skip"),
    ("大家讨论人工智能", "您好，可以帮忙。", "skip"),
    ("客服在吗", '<tool_call><parameter name="reply">内部参数</parameter></tool_call>', "skip"),
    ("客服在吗", '<think>未完成内容', "skip"),
    ("客服在吗", '{"reply":"你好","should_reply":false}', "skip"),
    ("客服在吗", '{"reply":"你好"}', "skip"),
    ("客服在吗", '{"reply":"你好","should_reply":"true"}', "skip"),
    ("客服在吗", '{"reply":"<tool_call>内部参数","should_reply":true}', "skip"),
    ("客服在吗", 'tool_call {"reply":"内部参数","should_reply":true}', "skip"),
    ("客服在吗", "不用回复", "skip"),
    ("客服在吗", "", "skip"),
    ("你们产品能做什么", '{"reply":"可以提供软件咨询。","should_reply":true}', "reply"),
])
def test_wechat_group_passive_visible_reply_only(im_env, message, raw, expected):
    mod = user_cs_im_bridge._cs_module()
    async def llm(system, prompt):
        return raw
    args = (321, "wechat", "group", "合成客服群", message, [], llm)
    result = asyncio.run(mod.handle_im_turn(*args, base_dir=im_env))
    assert result["action"] == expected
    if expected == "reply":
        assert result["reply"] in {"您好，客服在的，您有什么需要帮助的？", "可以提供软件咨询。"}
        duplicate = asyncio.run(mod.handle_im_turn(*args, base_dir=im_env))
        assert duplicate["action"] == "skip"


@pytest.mark.parametrize("channel,scene,raw,expected,reason", [
    ("wechat", "private", "您好，请问需要什么帮助？", "reply", ""),
    ("wechat", "private", "无需重新安装，登录后即可使用。", "reply", ""),
    ("wechat", "group", '{"reply":"无需重新安装，登录后即可使用。","should_reply":true}', "reply", ""),
    ("wechat", "private", '{"reply":"正常回复","should_reply":true}', "reply", ""),
    ("douyin", "private", "您好，请问需要什么帮助？", "reply", ""),
    ("wechat", "private", "不回复", "skip", "模型未返回有效回复正文"),
    ("wechat", "private", "不回应", "skip", "模型未返回有效回复正文"),
    ("wechat", "private", '<tool_call>{"reply":"内部参数","should_reply":true}</tool_call>', "skip", "模型未返回有效回复正文"),
    ("wechat", "private", "<think>未闭合", "skip", "模型未返回有效回复正文"),
    ("wechat", "group", "不回", "skip", "模型未返回有效回复正文"),
    ("wechat", "group", '{"reply":"无需回复","should_reply":true}', "skip", "模型未返回有效回复正文"),
    ("wechat", "group", '{"reply":"你好","should_reply":false}', "skip", "客服判断本条无需插话"),
    ("wechat", "group", '{"reply":"你好"}', "skip", "模型未返回有效回复正文"),
])
def test_passive_reply_distinguishes_skip_and_invalid(im_env, channel, scene, raw, expected, reason):
    mod = user_cs_im_bridge._cs_module()
    async def llm(system, prompt):
        return raw
    result = asyncio.run(mod.handle_im_turn(376, channel, scene, "合成会话", "客服在吗", [], llm, base_dir=im_env))
    assert result["action"] == expected
    if reason:
        assert result["reason"] == reason

def test_group_display_prefix_keeps_original_sender_deduplication(im_env, monkeypatch):
    mod = user_cs_im_bridge._cs_module()
    now = [1000.0]
    from customer_service_im import core
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: now[0]))
    prompts = []

    async def llm(_system, prompt):
        prompts.append(prompt)
        return json.dumps({"reply": f"这是第{len(prompts)}条咨询回复。", "should_reply": True})

    first = (477, "wechat", "group", "合成群", "wxid_synthetic_a: 客服在吗", ["对方：wxid_synthetic_a: 你好"], llm)
    assert asyncio.run(mod.handle_im_turn(*first, base_dir=im_env))["action"] == "reply"
    assert "wxid_synthetic" not in prompts[-1]
    assert "客服在吗" in prompts[-1] and "你好" in prompts[-1]
    now[0] += 8
    assert asyncio.run(mod.handle_im_turn(*first, base_dir=im_env))["action"] == "skip"
    second = (477, "wechat", "group", "合成群", "wxid_synthetic_b: 客服在吗", [], llm)
    assert asyncio.run(mod.handle_im_turn(*second, base_dir=im_env))["action"] == "reply"
    assert len(prompts) == 2 and "wxid_synthetic" not in prompts[-1]

def test_group_display_prefix_applies_existing_nontext_guard(im_env):
    mod = user_cs_im_bridge._cs_module()

    async def llm(_system, _prompt):
        pytest.fail("a non-text group notification must not reach the model")

    result = asyncio.run(mod.handle_im_turn(478, "wechat", "group", "合成群", "wxid_synthetic_a: [表情]", [], llm, base_dir=im_env))
    assert result["action"] == "skip"
