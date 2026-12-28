import pytest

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

    monkeypatch.setattr("app.application.ai_chat.compat.entry.execute_compat_chat", fake_chat)
    out = asyncio.run(generate_reply(object(), {"tenant_id": 1}, {"contact": "张三", "message": "报价发我"}))
    assert out["action"] == "send" and out["reply"] == "好的，明天发你"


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
