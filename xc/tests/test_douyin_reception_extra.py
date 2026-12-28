from __future__ import annotations

from tests.test_douyin_reception import (
    AsyncMock,
    pytest,
    reception,
    store,
)

@pytest.mark.asyncio
async def test_follow_clarification_goes_through_ai_decision(monkeypatch):
    import json

    from app.application.ai_chat.compat.direct_reply import direct_reply, trusted_douyin_history
    from app.application.tools import douyin_follow as follow
    from tests.test_application.test_direct_reply_lane import _body, _patch_answer

    body = _body("示例昵称")
    body.source = "douyin_dm"
    command = {"action": "douyin_follow", "kind": "name", "target": body.message, "check": True}
    answer = _patch_answer(monkeypatch, json.dumps(command))
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)
    execute = AsyncMock(return_value=("candidate", "仅查询"))
    monkeypatch.setattr(follow, "execute", execute)
    last = {"role": "assistant", "content": "任务未完成。" + follow.MISSING_TARGET}
    context = dict(conversation_id="douyin-bound", turn_id="turn-1", chat_approval_mode="full")
    token = follow.local_admin_request.set(True)
    try:
        with trusted_douyin_history(
            conversation_id="douyin-bound", turn_id="turn-1", message=body.message, recent=[last],
        ):
            result = await direct_reply(None, body, context)
        assert result["data"]["follow_status"] == "candidate"
        execute.assert_awaited_once_with(None, context, body.message, command)
        answer.assert_awaited()
    finally:
        follow.local_admin_request.reset(token)


def test_follower_lookup_target_stays_in_current_message():
    from app.domain.douyin_follow import target_from_message

    cmd = {"action": "douyin_follow", "kind": "fan", "target": "示例昵称", "check": True}
    assert target_from_message(cmd, "查粉丝 示例昵称") == ("fan", "示例昵称")
    assert not target_from_message(cmd, "查粉丝 另一个人")


@pytest.mark.asyncio
async def test_owner_followup_uses_delivered_topic_after_failed_turns(store, monkeypatch):
    from app.application.ai_chat.compat import direct_reply as lane, entry
    from app.application.tools import platform_read

    topic = "现在我有多少客户"
    for i, text in enumerate([topic, "你去管理端看呀", "根因是什么", "那你解决这个问题呀"]):
        key = "pair", "dm", str(i)
        assert reception.exchange(key, "draft", text, "未取得客户统计")
        assert reception.exchange(key, "claim", reply="未取得客户统计")
        assert reception.exchange(key, "receipt", reply="未取得客户统计")
    assert reception.exchange(("pair", "dm", "unsent"), "draft", "私人草稿", "未发送")
    history = reception.exchange(("pair", "dm", "new"), "history")
    monkeypatch.setattr(platform_read, "platform_read_allowed", lambda ctx: True)
    monkeypatch.setattr(lane, "_personal_recall", lambda *args: "")
    monkeypatch.setattr("app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
                        lambda payload, **kw: payload)
    async def classify(messages):
        assert messages[1]["content"] == topic
        assert messages[-1]["content"] == "现在呢"
        assert "未发送" not in str(messages)
        return {"choices": [{"message": {"content": '{"action":"read","queries":["enterprise_customers"]}'}}]}
    monkeypatch.setattr(lane.PersonaLlmClient, "chat_completion", AsyncMock(side_effect=classify))
    read = AsyncMock(return_value={"success": True, "data": {"enterprise_customers": 47}})
    monkeypatch.setattr(platform_read, "execute_platform_read", read)

    async def route(request, body):
        return await lane.direct_reply(request, body, {**body.context, "_actor_authorization": {}})
    monkeypatch.setattr(entry, "execute_compat_chat", route)
    reply = await reception.owner_reply(None, {}, "pair", "dm", "new", "现在呢", history)
    assert reply == "企业客户 47 位。"
    assert read.await_count == 1 and read.await_args.args[:3] == (
        "delivery", "overview", {"sections": ["enterprise_customers"]})


@pytest.mark.asyncio
async def test_quick_completion_falls_back_when_preferred_model_unavailable(monkeypatch):
    from contextlib import nullcontext

    import app.infrastructure.llm.client as llm_client

    models = []

    class FakeClient:
        def __init__(self, *, temperature, max_tokens, model):
            self.model = model
            models.append(model)

        async def chat_completion(self, messages):
            if self.model != "fallback/model":
                raise RuntimeError("model unavailable")
            return {"choices": [{"message": {"content": "好的，我来处理。"}}]}

    monkeypatch.setenv("XCAGI_ACK_MODEL", "preferred/model")
    monkeypatch.setattr(llm_client, "resolve_chat_model", lambda: "fallback/model")
    monkeypatch.setattr(reception, "PersonaLlmClient", FakeClient)
    monkeypatch.setattr(reception, "request_model_scope", lambda request: nullcontext())
    monkeypatch.setattr(reception, "model_rate_limit_scope", lambda context: nullcontext())
    monkeypatch.setattr(reception, "tenant_scope", lambda tenant: nullcontext())

    reply = await reception.ack_reply(None, {}, "帮我看一下本机文件")
    assert reply == "好的，我来处理。"
    assert models == ["preferred/model", "fallback/model"]

import hashlib
import hmac
import json
from types import SimpleNamespace

def fan_proof(scope, guest, event, message, media="", mode="manual"):
    digest = hashlib.sha256(media.encode()).hexdigest()
    body = f"xcagi-inbox-v2:{scope}:fan:{guest}:{mode}:{event}:{digest}:{message}"
    return hmac.digest(b"fixture", body.encode(), "sha256").hex()


def test_fan_approval_requires_signature_and_never_grants_tools(monkeypatch):
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    event_id = "f" * 64
    data = {"channel": "fan", "guest": "fan_slug_123456", "event": event_id, "message": "你好"}
    data["proof"] = fan_proof("binding", data["guest"], event_id, "你好")
    assert reception.inbox_approval(data, "binding", "你好") == {}
    full = dict(data, chat_approval_mode="full")
    full["proof"] = fan_proof("binding", data["guest"], event_id, "你好", mode="full")
    assert reception.inbox_approval(full, "binding", "你好") == {}
    assert reception.inbox_approval(data, "binding", "别的") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("with_image", [True, False])
async def test_comment_video_context_reaches_vision_reply_model(monkeypatch, with_image):
    import base64
    import io
    from contextlib import nullcontext

    from PIL import Image

    from app.application.agent_runtime import chat
    from app.application.ai_chat.compat import entry

    monkeypatch.setattr(chat, "xiaox_admin", lambda context: True)
    monkeypatch.setattr(entry, "execute_compat_chat", AsyncMock())
    monkeypatch.setattr(reception, "request_model_scope", lambda request: nullcontext())
    model = AsyncMock(
        return_value={"choices": [{"message": {"content": '{"action":"reply","reply":"眼镜翻译追人计划这段太逗了"}'}}]}
    )
    monkeypatch.setattr(reception.PersonaLlmClient, "chat_completion", model)
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "blue").save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    reply = await reception.owner_reply(
        None,
        {"tenant_id": "1", "_actor_authorization": {}, "recent_messages": [{"content": "private"}]},
        "bound",
        "comment",
        "a" * 64,
        "@修茈小x 看一下",
        [],
        {"video_text": "AI眼镜帮主人点牛肉面",
         "multimodal_attachments": [{"kind": "image", "data_url": data_url}] if with_image else []},
    )
    assert reply == "眼镜翻译追人计划这段太逗了"
    entry.execute_compat_chat.assert_not_awaited()
    sent = model.await_args.args[0]
    assert "60字" in sent[0]["content"]
    assert "private" not in str(sent)
    if not with_image:
        assert "未提供画面" in sent[0]["content"]
        assert "已提供该视频的真实画面截图" not in sent[0]["content"]
        assert isinstance(sent[-1]["content"], str)
        assert "AI眼镜帮主人点牛肉面" in sent[-1]["content"]
        assert "@修茈小x 看一下" in sent[-1]["content"]
        assert "不推测画面" in sent[-1]["content"]
        return
    assert "真实画面" in sent[0]["content"]
    assert isinstance(sent[-1]["content"], list)
    texts = [p.get("text", "") for p in sent[-1]["content"] if isinstance(p, dict) and p.get("type") == "text"]
    assert any("AI眼镜帮主人点牛肉面" in t and "@修茈小x 看一下" in t for t in texts)
    assert any(isinstance(p, dict) and p.get("type") == "image_url" for p in sent[-1]["content"])


def _patch_respond_env(monkeypatch):
    from app.fastapi_routes import xcmax_admin

    monkeypatch.setattr(
        xcmax_admin, "_market_admin_proxy", AsyncMock(return_value={"level": 5, "identity_id": "x"})
    )
    monkeypatch.setattr(reception, "account", lambda ctx: (("1", "2", "3"), "bound"))
    monkeypatch.setattr(
        reception.wallet,
        "browser_accounts",
        lambda scope, p: {"role": "接待账号" if p[0] == "self" else "本人账号"},
    )
    monkeypatch.setattr(reception.wallet, "chat_contacts", lambda *a: [])
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")


@pytest.mark.asyncio
async def test_fan_respond_verifies_proof_caps_reply_and_skips_bad_signature(store, monkeypatch):
    _patch_respond_env(monkeypatch)
    calls = []

    async def owner_reply(request, context, binding, channel, event_id, message, history, approval):
        calls.append((channel, message, approval))
        return "哈" * 250

    monkeypatch.setattr(reception, "owner_reply", owner_reply)
    monkeypatch.setattr("app.application.user_cs_im_bridge.reply_douyin", AsyncMock(return_value=None))
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    fan_slug = "MS4wLjABAAAAfanTestSlug00000000000001"
    event_id = "8" * 64
    msg = "这个怎么用呀"
    data = {
        "action": "draft", "scope": "bound", "service": "a", "profile": "owner_slug_123456",
        "owner": "c", "guest": fan_slug, "message": msg, "event": event_id, "channel": "fan",
    }
    data["proof"] = fan_proof("bound", fan_slug, event_id, msg)
    result = await reception.respond(request, {}, data)
    assert result["action"] == "send" and len(result["reply"]) == 200 and "桌面端" not in result["reply"]
    assert calls[0][0] == "fan" and "chat_approval_mode" not in calls[0][2]

    bad = dict(data, event="7" * 64)
    bad["proof"] = fan_proof("bound", fan_slug, "6" * 64, msg)
    skipped = await reception.respond(request, {}, bad)
    assert skipped["action"] == "skip" and len(calls) == 1

    spoof_owner = dict(data, event="5" * 64, guest="owner_slug_123456")
    with pytest.raises(PermissionError):
        await reception.respond(request, {}, spoof_owner)


@pytest.mark.asyncio
async def test_comment_respond_accepts_video_frames_and_context(store, monkeypatch):
    import json

    _patch_respond_env(monkeypatch)
    captured = {}
    calls = []

    async def owner_reply(request, context, binding, channel, event_id, message, history, approval):
        captured.update(channel=channel, approval=approval)
        calls.append(message)
        return "看完啦，眼镜把悄悄话都翻出来了"

    monkeypatch.setattr(reception, "owner_reply", owner_reply)
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    frame = "data:image/jpeg;base64,/9j/4AAQ"
    data = {
        "action": "draft", "scope": "bound", "service": "a", "profile": "owner_slug_123456",
        "owner": "c", "message": "@修茈小x 看一下", "event": "d" * 64, "channel": "comment",
        "media": json.dumps([frame]), "video_text": "AI手语翻译眼镜视频",
    }
    result = await reception.respond(request, {}, data)
    assert result["action"] == "send" and result["reply"] == "看完啦，眼镜把悄悄话都翻出来了"
    assert captured["channel"] == "comment"
    assert captured["approval"]["video_text"] == "AI手语翻译眼镜视频"
    assert captured["approval"]["multimodal_attachments"] == [{"kind": "image", "data_url": frame}]

    bad_media = dict(data, event="e" * 64, media=json.dumps(["data:video/mp4;base64,AAAA"]))
    rejected = await reception.respond(request, {}, bad_media)
    assert rejected["action"] == "skip" and len(calls) == 1
