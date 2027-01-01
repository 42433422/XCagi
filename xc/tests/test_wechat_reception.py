import pytest

from app.application import wechat_reception
from app.application.wechat_reception import build_wechat_prompt, clean_wechat_reply, generate_reply


def test_validate_moment_request(tmp_path):
    from app.application.wechat_reception import validate_moment_request

    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG\r\n")
    spec = validate_moment_request({"text": "  你好  ", "images": [str(img)], "visibility": "private"})
    assert spec == {"text": "你好", "images": [str(img.resolve())], "visibility": "private", "file_keys": []}
    assert validate_moment_request({"text": "默认公开"})["visibility"] == "public"

    for bad in (
        {"text": "x", "visibility": "friends"},
        {"text": ""},
        {"images": ["a.pdf"], "text": "图"},
        {"images": [str(tmp_path / "missing.png")], "text": "图"},
        {"text": "x", "images": [str(img)] * 10},
        {"text": "x" * 1801},
    ):
        with pytest.raises(ValueError):
            validate_moment_request(bad)


def test_prompt_and_clean_reply():
    p = build_wechat_prompt("张三", "在吗", ["对方: 你好", "我: 在"], False)
    assert "张三" in p and "在吗" in p and "微信好友" in p
    assert "收钱" in p and "发钱" in p and "已收款/已到账" in p
    message = "老板，派工请在管理端安排。"
    wire = f"<tool_call><function=respond_to_message><parameter=message>{message}</parameter></function></tool_call>"
    assert clean_wechat_reply(wire) == message
    for invalid in (wire[:-12], wire * 2, wire.replace("respond_to_message", "dispatch"), "回复" + wire):
        assert clean_wechat_reply(invalid) == ""
    assert clean_wechat_reply("```\n你好呀！  \n```") == "你好呀！"


import asyncio


def test_generate_reply_success(monkeypatch):
    async def fake_chat(request, body):
        assert body.source == "wechat_auto"
        assert body.context["conversation_id"].startswith("wechat-auto-")
        assert body.context["memory_capture_enabled"] is True
        assert body.context["memory_recall_query"] == "报价发我"
        assert "微信好友「张三」发来：报价发我" in body.context["memory_capture_message"]
        return {"success": True, "response": "  好的，明天发你  "}

    async def no_cs(*args, **kwargs):
        return None

    monkeypatch.setattr("app.application.user_cs_im_bridge.reply_wechat", no_cs)
    monkeypatch.setattr("app.application.ai_chat.compat.entry.execute_compat_chat", fake_chat)
    out = asyncio.run(generate_reply(object(), {"tenant_id": 1}, {"contact": "张三", "message": "报价发我"}))
    assert out["action"] == "send" and out["reply"] == "好的，明天发你"


def test_generate_reply_routes_non_campus_to_user_cs(monkeypatch):
    from app.application import user_cs_im_bridge

    monkeypatch.setattr(wechat_reception, "campus_role_for_contact", lambda uid, c: None)
    calls = {}

    async def cs_reply(request, context, **kwargs):
        calls.update(kwargs)
        return {"action": "reply", "reply": "您好，我是用户客服员工"}

    monkeypatch.setattr(user_cs_im_bridge, "reply_wechat", cs_reply)
    out = asyncio.run(generate_reply(object(), {"user_id": 2}, {"contact": "新加客户", "message": "你们做什么的"}))
    assert out == {"action": "reply", "reply": "您好，我是用户客服员工"}
    assert calls["is_group"] is False


def test_generate_reply_campus_takes_priority_over_cs(monkeypatch):
    from app.application import user_cs_im_bridge

    monkeypatch.setattr(user_cs_im_bridge, "is_explicit_wechat_contact", lambda c: False)
    monkeypatch.setattr(wechat_reception, "campus_role_for_contact", lambda uid, c: "client")
    called = {"cs": False}

    async def cs_reply(*args, **kwargs):
        called["cs"] = True
        return {"action": "reply", "reply": "客服"}

    async def campus_reply(*args, **kwargs):
        return {"action": "queued"}

    monkeypatch.setattr(user_cs_im_bridge, "reply_wechat", cs_reply)
    monkeypatch.setattr(wechat_reception, "_generate_campus_reply", campus_reply)
    out = asyncio.run(generate_reply(object(), {"user_id": 2}, {"contact": "变树", "message": "你好"}))
    assert out == {"action": "queued"} and called["cs"] is False


def test_generate_reply_explicit_cs_contact_overrides_campus(monkeypatch):
    from app.application import user_cs_im_bridge

    monkeypatch.setattr(user_cs_im_bridge, "is_explicit_wechat_contact", lambda c: True)
    monkeypatch.setattr(wechat_reception, "campus_role_for_contact", lambda uid, c: "client")

    async def cs_reply(*args, **kwargs):
        return {"action": "reply", "reply": "用户客服专属接管"}

    monkeypatch.setattr(user_cs_im_bridge, "reply_wechat", cs_reply)
    out = asyncio.run(generate_reply(object(), {"user_id": 2}, {"contact": "变树", "message": "你好"}))
    assert out["reply"] == "用户客服专属接管"


def test_generate_reply_skip_empty():
    out = asyncio.run(generate_reply(object(), {}, {"message": "  "}))
    assert out["action"] == "skip"


def test_sync_wechat_memory_uses_shared_owner(monkeypatch):
    from app.application import wechat_reception as wr

    captured = {}

    class Service:
        def propose_memory_candidate(self, owner, kind, key, value, **kwargs):
            captured.update(owner=owner, kind=kind, key=key, value=value, **kwargs)
            return {"success": True, "created": True}

    monkeypatch.setattr(
        "app.application.agent_task_context.authorized_personal_memory_id",
        lambda ctx: "personal-memory:v1:shared",
    )
    monkeypatch.setattr(
        "app.domain.shared_services.user_memory_service.get_user_memory_service",
        lambda: Service(),
    )
    wr.sync_wechat_memory(
        {"tenant_id": "2", "user_id": "3", "actor_id": "3", "turn_id": "evt1"},
        "张三",
        "在吗",
        "在的",
        False,
    )
    assert captured["owner"] == "personal-memory:v1:shared"
    assert captured["kind"] == "episodic"
    assert captured["activate_personal_capture"] is True
    assert "微信好友「张三」" in captured["value"]["statement"]
    assert "在吗" in captured["value"]["statement"]


@pytest.mark.asyncio
async def test_signed_admin_owner_with_local_user_role(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from starlette.requests import Request

    from app.application import desktop_admin_gate as gate
    from app.application import user_cs_im_bridge
    from app.infrastructure.auth.agent_mod_scope import _actor_binding

    monkeypatch.delenv("XCAGI_PRIMARY_ADMIN", raising=False)
    monkeypatch.setenv("XCAGI_AGENT_ACTOR_BINDING_KEY", "isolated-test-only" * 4)
    user = SimpleNamespace(id=3, tenant_id=2, role="user", tier="admin", market_user_id=None)
    row = SimpleNamespace(id=99, user=user, market_user_id=1, tenant_id=2,
                          market_is_admin=True, account_kind="admin", impersonating_market_user_id=None)
    context = {"user_id": 3, "actor_id": 3, "tenant_id": "2", "_local_admin_request": True,
               "_actor_authorization": _actor_binding(row)}
    req = Request({"type":"http","headers":[(b"x-xcmax-client-shell",b"admin"),
                                           (b"cookie",b"admin_session_id=fixture")]})
    monkeypatch.setattr(gate,"verified_local_admin",lambda sid: sid == "fixture")
    monkeypatch.setattr(user_cs_im_bridge,"is_explicit_wechat_contact",lambda c: False)
    monkeypatch.setattr(wechat_reception,"campus_role_for_contact",lambda uid,c: "boss")
    campus = AsyncMock(return_value={"action":"queued"})
    monkeypatch.setattr(wechat_reception,"_generate_campus_reply",campus)
    llm = AsyncMock(return_value="你好")
    monkeypatch.setattr(wechat_reception,"_campus_llm_caller",lambda *args: llm)
    from unittest.mock import Mock

    service = Mock()
    service.list_memories.return_value = [
        {"value": {"statement": "简短回复"}},
        {"value": {"statement": "不可外传的管理资料"}},
    ]
    monkeypatch.setattr("app.application.agent_task_context.authorized_personal_memory_id", lambda ctx: "owner3")
    monkeypatch.setattr("app.domain.shared_services.user_memory_service.get_user_memory_service", lambda: service)
    body = {"contact":"合成老板","message":"在不","is_group":False,"history":["对方：上一轮对话"]}
    token = gate.local_admin_request.set(True)
    try:
        check = {**body, "action": "owner_check", "message": ""}
        assert await generate_reply(req, context, check) == {"eligible": True}
        for changes in ({"tenant_id": "9"}, {"actor_id": 99}, {"mod_id": "unrelated"}):
            assert await generate_reply(req, {**context, **changes}, check) == {"eligible": False}
        assert await generate_reply(req, context, {**check, "is_group": True}) == {"eligible": False}
        llm.assert_not_called()
        result = await generate_reply(req,context,body)
        assert result["action"] == "send" and result["boss_route_target"] == "xiaox_text"
        campus.assert_not_called()
        system, prompt = llm.await_args.args
        assert "你是小X" in system and "称呼用‘老板’" in system and "一句话" in system
        assert "上一轮对话" in prompt and "在不" in prompt
        assert "不可外传" not in system + prompt
        service.list_memories.assert_called_once_with("owner3", status="active", memory_type="preference")
        capture = service.propose_memory_candidate.call_args
        assert capture.args[0] == "owner3" and capture.kwargs["activate_personal_capture"] is False
        for changes in ({"tenant_id":"9"},{"actor_id":99},{"mod_id":"coating-industry"},
                        {"_local_admin_request":False},{"_actor_authorization":{}}):
            flags = wechat_reception._configured_boss_route_observation({**context,**changes},3,req)
            assert not wechat_reception._configured_boss_admin_route(context,3,flags)
        await generate_reply(req,context,{**body,"is_group":True})
        campus.assert_awaited_once()
    finally:
        gate.local_admin_request.reset(token)


def test_settled_campus_order_falls_back_to_normal_xiaox_chat(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from app.application import user_cs_im_bridge

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_CAMPUS_SALES_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(wechat_reception, "_CAMPUS_MODULE", None)
    monkeypatch.setattr(user_cs_im_bridge, "is_explicit_wechat_contact", lambda c: False)
    monkeypatch.setattr(user_cs_im_bridge, "looks_like_group", lambda c: False)
    monkeypatch.setattr(wechat_reception, "_wechat_bridge_modules", lambda: [])

    async def no_cs(*args, **kwargs):
        return None

    async def fake_chat(request, body):
        return {"success": True, "response": "新年快乐！祝你心想事成"}

    monkeypatch.setattr("app.application.user_cs_im_bridge.reply_wechat", no_cs)
    monkeypatch.setattr("app.application.ai_chat.compat.entry.execute_compat_chat", fake_chat)

    campus = AsyncMock(return_value={"action": "queued"})
    monkeypatch.setattr(wechat_reception, "_generate_campus_reply", campus)
    before = asyncio.run(generate_reply(object(), {"user_id": 7}, {"contact": "变树", "message": "新年快乐"}))
    assert before["action"] == "queued" and campus.called

    campus.reset_mock()
    wechat_reception._campus_module().set_order_settled(7, True)
    out = asyncio.run(generate_reply(object(), {"user_id": 7}, {"contact": "变树", "message": "新年快乐"}))
    assert not campus.called
    assert out["action"] == "send" and out["reply"] == "新年快乐！祝你心想事成"
