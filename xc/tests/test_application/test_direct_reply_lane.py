"""Direct reply lane: eligibility, model decision and stream dispatch."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.ai_chat.compat import direct_reply as lane
from app.application.ai_chat.compat.direct_reply_analysis import (
    _deterministic_read_answer,
    _Inventory,
)
from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.application.ai_chat.compat.streaming import CompatStream
from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_platform_read_capabilities import _market_admin


def _as_primary_admin(monkeypatch):
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)


def _body(message: str = "正常", mode: str = "online") -> XcagiCompatChatBody:
    return XcagiCompatChatBody(message=message, mode=mode, context={})


def _context(**overrides):
    return {"conversation_id": "direct-session", **overrides}


@pytest.fixture(autouse=True)
def _offline_flag(monkeypatch):
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: False)


@pytest.mark.parametrize(
    "message, context, expected",
    [
        ("正常", {}, True),
        ("你好", {}, True),
        ("谢谢你的帮助", {}, True),
        ("正常", {"agent_runtime_run_id": "run_x"}, False),
        ("正常", {"attachment_upload_ids": ["u1"]}, False),
        ("正常", {"artifact_ids": ["a1"]}, False),
        ("帮我查一下本月销售额是多少", {}, True),  # prefilter only; the model declines
        ("发货单 12345 查一下", {}, True),  # IDs are allowed through the model prefilter.
        ("继续", {}, False),
        ("x" * (lane.MAX_DIRECT_CHARS + 1), {}, False),
        (" ", {}, False),
    ],
)
def test_direct_reply_eligibility(message, context, expected):
    assert lane.direct_reply_eligible(_body(message), _context(**context)) is expected


@pytest.mark.parametrize("name", ["XC智能会计", "XC-SMART-accountant"])
@pytest.mark.parametrize("source", ["normal", "pro"])
async def test_named_employee_skips_direct_answer(monkeypatch, name, source):
    from app.infrastructure.mods.employee_registry import get_employee_registry

    pack = {"name": "XC智能会计", "pack_id": "xc-smart-accountant", "employee": {}}
    monkeypatch.setattr(get_employee_registry(), "list_packs", lambda: [pack])
    body = _bound_turn(source, f"请实际调用{name}回答，186减159是多少？", _actor_authorization={})
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"27"}')
    stream, backend = _stream(None)
    assert [event async for event in stream.run(Mock(), body)] == [b"backend"]
    assert backend.calls == 1
    call.assert_not_awaited()


def test_direct_reply_eligibility_skips_offline(monkeypatch):
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: True)
    assert lane.direct_reply_eligible(_body("正常", mode="offline"), _context()) is False


def _model_response(content: str):
    return {"choices": [{"message": {"content": content}}]}


@pytest.mark.parametrize("text,action", [
    ("<tool_call><function=enterprise><parameter=task>查询模块和员工</parameter></function></tool_call>", "enterprise"),
    ('{"action":"reply","reply":"我这就去查，稍等。"}', "enterprise"),
    ('{"action":"reply","reply":"好的，收到。"}', "reply"),
])
def test_decision_action(text, action):
    decision = lane._decision(_model_response(text))
    assert decision["action"] == action and (action != "reply" or decision["reply"] == "好的，收到。")


def _patch_answer(monkeypatch, content):

    call = AsyncMock(return_value={"choices": [{"message": {"content": content}}]})
    monkeypatch.setattr(PersonaLlmClient, "chat_completion", call)
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.model_rate_limit_scope",
        lambda context: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.infrastructure.tenant_scope.tenant_scope",
        lambda tenant: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
        lambda payload, **kwargs: {**payload, "run_id": "direct-run"},
    )
    return call


@pytest.mark.parametrize(
    "message, expected",
    [
        ("58 占 198 的百分之多少", "29.29%"),
        ("198 的 30% 是多少", "59.4"),
        ("计算 1+2*3", "1+2*3 = 7"),
        ("58 比 198 少百分之多少", "少约 70.71%"),
    ],
)
async def test_simple_math_answers_without_model_or_runtime(monkeypatch, message, expected):
    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    payload = await lane.direct_reply(Mock(), _body(message), _context())
    assert payload is not None and payload["success"] is True
    assert expected in payload["response"]
    assert payload["data"]["model_called"] is False
    call.assert_not_awaited()


async def test_local_admin_generate_image_returns_markdown_image(monkeypatch):
    from app.application import media_companion

    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    _as_primary_admin(monkeypatch)
    monkeypatch.setattr(
        media_companion,
        "generate_images",
        lambda context, prompt: (["data:image/png;base64,AAAA"], None),
    )
    payload = await lane.direct_reply(
        Mock(),
        _body("生成一张蓝色方块图片"),
        _context(_local_admin_request=True, local_user_id="1", tenant_id=1),
    )
    assert payload is not None and payload["success"] is True
    assert "![生成图片](data:image/png;base64,AAAA)" in payload["response"]
    assert payload["data"]["model_called"] is False
    call.assert_not_awaited()


@pytest.mark.parametrize("label,kind,mime", [("表情包", "image", "image/png"), ("视频", "video", "video/mp4")])
async def test_local_admin_saves_and_sends_media(monkeypatch, tmp_path, label, kind, mime):
    import base64
    import io

    from PIL import Image

    from app.application import media_companion

    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    _as_primary_admin(monkeypatch)
    monkeypatch.setattr(media_companion, "get_app_data_dir", lambda: str(tmp_path))
    data = b"\x00\x00\x00\x18ftypmp42"
    if kind == "image":
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), "red").save(buf, format="PNG")
        data = buf.getvalue()
    prefix = f"data:{mime};base64,"
    context = _context(_local_admin_request=True, local_user_id="1", tenant_id=1)
    attachment = {"kind": kind, "data_url": prefix + base64.b64encode(data).decode()}
    saved = await lane.direct_reply(
        Mock(), _body("存" + label), dict(context, multimodal_attachments=[attachment])
    )
    assert saved is not None and "已存为" + label in saved["response"]
    sent = await lane.direct_reply(Mock(), _body("发" + label), context)
    assert sent is not None and f"![{label}]({prefix}" in sent["response"]
    call.assert_not_awaited()


def test_generated_image_url_is_materialized_for_sending(monkeypatch):
    from app.application import media_companion
    from app.application.tools.workflow_tools import dispatch

    monkeypatch.setattr(
        dispatch,
        "execute_registered_workflow_tool",
        lambda name, action, params: {"success": True, "images": ["https://cdn.example/a.png"]},
    )
    monkeypatch.setattr(
        media_companion,
        "_fetch_image_data_url",
        lambda url: "data:image/png;base64,AAAA",
    )
    urls, error = media_companion.generate_images({"idempotency_key": "turn-1"}, "蓝色方块")
    assert error is None and urls == ["data:image/png;base64,AAAA"]


def test_router_prompt_keeps_pure_math_out_of_the_runtime():
    assert "纯算术" in lane._ROUTER_PROMPT
    assert "不转 enterprise" in lane._ROUTER_PROMPT


async def test_direct_model_retries_once_on_transient_timeout(monkeypatch):

    call = _patch_answer(monkeypatch, "")
    call.side_effect = [TimeoutError("slow"), _model_response('{"action":"reply","reply":"已经恢复。"}')]
    payload = await lane.direct_reply(Mock(), _body("你好"), _context())
    assert payload["success"] is True and payload["response"] == "已经恢复。"
    assert call.await_count == 2


async def test_direct_model_timeout_reports_after_one_retry(monkeypatch):

    call = _patch_answer(monkeypatch, "")
    call.side_effect = TimeoutError("slow")
    payload = await lane.direct_reply(Mock(), _body("你好"), _context())
    assert payload["success"] is False
    assert payload["error_code"] == "model_request_timeout"
    assert "重试一次" in payload["response"]
    assert call.await_count == 2


async def test_direct_read_keeps_available_facts_when_another_read_fails(monkeypatch):
    from app.application.ai_chat.compat import direct_reply as lane

    async def observe(key, context):
        if key == "market":
            return {"counts": {"total": 3, "pending": 1, "listed": 2, "restricted": 0, "delisted": 0},
                    "source": "market_admin_catalog"}
        return {"error_code": "platform_read_timeout", "message": "交付接口长时间未响应，请稍后重试。"}

    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed",
                        lambda context: True)
    monkeypatch.setattr(lane, "_observe", observe)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
        lambda payload, **kwargs: {**payload, "run_id": "direct-run"},
    )
    payload = await lane._read_reply(
        _body("查一下交付情况"),
        _context(),
        {"action": "read", "queries": ["market", "delivery"]},
        None,
    )
    assert payload["success"] is False
    assert "商品总数 3" in payload["response"]
    assert "交付接口长时间未响应" in payload["response"]


async def test_direct_read_retries_once_on_transient_failure(monkeypatch):
    from app.application.tools.platform_read import valid_observation

    calls = []

    async def read(tool, action, params, context):
        calls.append(tool)
        if len(calls) == 1:
            raise TimeoutError("slow")
        result = {
            "success": True,
            "data": {
                "counts": {"total": 3, "pending": 1, "listed": 2, "restricted": 0, "delisted": 0},
                "source": "market_admin_catalog",
            },
        }
        assert valid_observation(tool, action, params, result)
        return result

    monkeypatch.setattr(
        "app.application.tools.platform_read.execute_platform_read", read
    )
    result = await lane._observe("market", {"user_id": "7", "local_user_id": 7})
    assert result["counts"]["total"] == 3
    assert calls == ["market", "market"]


async def test_numbered_order_defers_to_enterprise_and_raw_reads_never_reach_model(monkeypatch):
    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    assert await lane.direct_reply(Mock(), _body("发货单 12345 查一下"), _context()) is None
    call.assert_awaited_once()
    call.reset_mock()
    assert await lane.direct_reply(Mock(), _body("查询原始数据库表结构"), _context()) is None
    call.assert_not_awaited()


@pytest.mark.parametrize("second,ok", [("很好", True), (lane.QUEUE_NOTICE, False), ('{"action":"enterprise"}', False)])
async def test_queue_notice_is_not_an_answer_or_permission_to_dispatch(monkeypatch, second, ok):
    history = [{"role": "assistant", "content": lane.QUEUE_NOTICE}]
    assert len(lane._messages(_body(), _context(), False, history=history)) == 2
    call = _patch_answer(monkeypatch, "")
    call.side_effect = [_model_response(lane.QUEUE_NOTICE), _model_response(second)]
    result = await lane.direct_reply(Mock(), _body("Hello how are you"), _context())
    assert call.await_count == 2 and result["success"] is ok
    assert result["response" if ok else "error_code"] == ("很好" if ok else "invalid_direct_reply")


async def test_direct_reply_returns_payload_for_reply_action(monkeypatch):
    _patch_answer(monkeypatch, '{"action":"reply","reply":"我运行正常，随时可以开始。"}')
    payload = await lane.direct_reply(Mock(), _body(), _context())
    assert payload is not None
    assert payload["success"] is True
    assert payload["response"] == "我运行正常，随时可以开始。"
    assert payload["data"]["lane"] == "direct"
    assert payload["run_id"] == "direct-run"


@pytest.mark.parametrize(
    "content",
    [
        '{"action":"enterprise"}',
        '{"action":"reply","reply":"   "}',
        '{"action":"reply","reply":"..."}',
        '{"action":"reply","reply":"…"}',
        '{"action":"reply","reply":"。。。 "}',
        '{"action":"reply","reply":"不超过80字的一句话回复"}',
        '{"action":"reply","reply":"这里填写真实回复正文"}',
        "...",
        "{}",
        '{"action":"enterprise","action":"reply","reply":"yes"}',
        '{"action":"reply","reply":"one","reply":"two"}',
        '{"action":"reply","reply":true}',
        '{"action":"reply","reply":42}',
        '{"action":"reply","reply":["yes"]}',
        '{"action":"reply","reply":{"a":1}}',
        '{"action":"reply","reply":NaN}',
        '{"action":"reply","reply":1e999}',
        '{"action":"reply","reply":"\\ud800"}',
        '{"action":"unknown","reply":"yes"}',
        None,
        {"action": "reply", "reply": "yes"},
    ],
)
async def test_direct_reply_defers_without_a_valid_reply(monkeypatch, content):
    _patch_answer(monkeypatch, content)
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


@pytest.mark.parametrize(
    "content, expected",
    [
        ('{"action":"reply","reply":"你好 🌱"}', "你好 🌱"),
        (' \n{"action":"reply","reply":"yes"}\t', "yes"),
        ('{"action":"reply","reply":"yes","extra":1}', "yes"),
        ('prefix {"action":"reply","reply":"yes"} suffix', "yes"),
        ('{"action":"reply","reply":"yes"} suffix', "yes"),
        ('```json\n{"action":"reply","reply":"yes"}\n```', "yes"),
        ('703</think>你好', '你好'),
        ('<think>先想想</think>```\n{"action":"reply","reply":"yes"}\n```', "yes"),
        ('{"reply":"yes"}', "yes"),
        ('{"content":"yes"}', "yes"),
        ("不是 JSON，直接回答", "不是 JSON，直接回答"),
        ("```\n纯文本答案\n```", "纯文本答案"),
    ],
)
async def test_direct_reply_accepts_exact_protocol(monkeypatch, content, expected):
    _patch_answer(monkeypatch, content)
    payload = await lane.direct_reply(Mock(), _body(), _context())
    assert payload is not None
    assert payload["response"] == expected


@pytest.mark.parametrize(
    "message",
    ["暂停流程", "中断流程", "停止流程", "取消流程", "/interrupt", " /INTERRUPT "],
)
async def test_workflow_interrupt_never_calls_direct_model(monkeypatch, message):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(workflow_state={"step": "active"})
    assert await lane.direct_reply(Mock(), _body(message), context) is None
    call.assert_not_awaited()


async def test_direct_reply_defers_when_model_call_fails(monkeypatch):

    _patch_answer(monkeypatch, "").side_effect = ConnectionError("upstream unavailable")
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


def _stream(direct_payload):
    async def backend(request, body, *, ai_tier):  # pragma: no cover - asserted via spy
        backend.calls += 1
        yield b"backend"
        return

    backend.calls = 0
    stream = CompatStream(
        admission=SimpleNamespace(context=lambda request, context, message: dict(context or {})),
        fast_paths=SimpleNamespace(prepare_online=AsyncMock(side_effect=AssertionError)),
        persona=SimpleNamespace(enrich=AsyncMock()),
        trace=lambda payload, **kwargs: payload,
        encode_event=lambda payload: payload,
        resolve_tier=lambda request: "standard",
        backend=backend,
        logger=__import__("logging").getLogger(__name__),
    )
    return stream, backend


async def test_stream_answers_directly_without_invoking_the_runtime(monkeypatch):
    from app.application.ai_chat.compat import entry

    _patch_answer(monkeypatch, '{"action":"reply","reply":"我在，正常。"}')
    stream, backend = _stream(None)
    saved = Mock()
    monkeypatch.setattr(entry, "assert_p2_elevated_claim_or_raise", Mock())
    monkeypatch.setattr(entry, "_admission", lambda: stream.admission)
    monkeypatch.setattr(entry, "_fast_paths", lambda: stream.fast_paths)
    monkeypatch.setattr(entry, "_xcagi_planner_stream_bytes_async", backend)
    monkeypatch.setattr(entry, "_record_stream_result", saved)
    events = []
    async for chunk in entry._prepared_chat_stream(Mock(), _body(), ai_tier="standard"):
        saved.assert_called_once()
        events.append(json.loads(chunk.decode().removeprefix("data:").strip()))
    assert saved.call_args.args[2:] == ("completed", asyncio.get_running_loop())
    assert backend.calls == 0
    assert "".join(event["text"] for event in events if event["type"] == "token") == "我在，正常。"
    assert events[-1]["type"] == "done"
    assert events[-1]["result"]["run_id"] == "direct-run"
    assert events[-1]["result"]["execution_state"] == "completed"


async def test_execution_request_cannot_finish_with_generic_reply(monkeypatch):
    model = _patch_answer(monkeypatch, '{"action":"reply","reply":"通用说明。"}')
    stream, backend = _stream(None)
    body = _body("现在请按方案执行。核对上个月的到货记录。")
    assert [item async for item in stream.run(Mock(), body, ai_tier="standard")] == [b"backend"]
    assert backend.calls == 1
    model.assert_not_awaited()


async def test_stream_falls_back_to_the_runtime(monkeypatch):
    monkeypatch.setattr(
        "app.application.ai_chat.compat.direct_reply.direct_reply",
        AsyncMock(return_value=None),
    )
    stream, backend = _stream(None)
    events = [event async for event in stream.run(Mock(), _body(), ai_tier="standard")]
    assert backend.calls == 1
    assert events == [b"backend"]


async def test_direct_memory_uses_only_authorized_records(monkeypatch):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"收到"}')
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: False)
    owner = Mock(return_value="")
    recall = Mock(return_value=[{"content": "先前已回复一条"}])
    monkeypatch.setattr("app.application.agent_task_context.authorized_personal_memory_id", owner)
    monkeypatch.setattr("app.application.user_memory.retrieve.recall_scoped_memories", recall)
    context = _context(_actor_authorization={}, chat_memory_evidence="forged", _chat_memory_evidence_authorized=True)
    await lane.direct_reply(Mock(), _body("之前回过吗"), context)
    recall.assert_not_called()
    assert "forged" not in str(call.await_args)
    owner.return_value = "verified-owner"
    await lane.direct_reply(Mock(), _body("之前回过吗"), context)
    recall.assert_called_once_with("verified-owner", "之前回过吗", limit=3)
    messages = call.await_args.args[0]
    assert [m["role"] for m in messages] == ["system", "user"]
    turn = json.loads(messages[-1]["content"])
    assert "先前已回复一条" in turn["reference"]
    assert turn["request"] == "之前回过吗" and "forged" not in str(messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [
    "看视频", "看看我发的视频", "给我看看视频里有什么", "视频画面里发生了什么？", "收藏的视频里有什么？",
])
async def test_visual_turn_uses_ordered_pixels_and_drops_inline_data(monkeypatch, question):
    import base64
    import io

    import av
    from PIL import Image

    buf = io.BytesIO()
    with av.open(buf, mode="w", format="mp4") as video:
        stream = video.add_stream("libx264", rate=3)
        stream.width = stream.height = 64
        for color in ("red", "green", "blue"):
            video.mux(stream.encode(av.VideoFrame.from_image(Image.new("RGB", (64, 64), color))))
        video.mux(stream.encode())
    clip = base64.b64encode(buf.getvalue()).decode()
    context = _context(_local_admin_request=True, local_user_id="1", tenant_id=1,
                       multimodal_attachments=[{"kind": "video", "data_url": "data:video/mp4;base64," + clip}])
    _as_primary_admin(monkeypatch)
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"ok"}')
    assert (await lane.direct_reply(Mock(), _body(question), context))["success"]
    parts = call.await_args.args[0][-1]["content"]
    frames = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
    assert len(frames) == 1
    board = Image.open(io.BytesIO(base64.b64decode(frames[0].split(",")[1])))
    pixels = [board.getpixel(xy) for xy in [(100, 72), (300, 72), (100, 188)]]
    assert "0.000s、0.333s、0.667s" in parts[-2]["text"]
    assert [rgb.index(max(rgb)) for rgb in pixels] == [0, 1, 2]
    assert clip not in str(context)


@pytest.mark.parametrize("command", ["存视频", "发视频"])
async def test_sampled_video_never_saved_or_sent_as_original(monkeypatch, command):
    call = _patch_answer(monkeypatch, "")
    _as_primary_admin(monkeypatch)
    context = _context(_local_admin_request=True, local_user_id="1", tenant_id=1,
                       multimodal_attachments=[{"kind": "video", "analysis_only": True,
                                                "data_url": "data:video/webm;base64,AAAA"}])
    result = await lane.direct_reply(Mock(), _body(command), context)
    assert result["error_code"] == "video_preview_only"
    call.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_pixels_never_go_to_text_model(monkeypatch):
    call = _patch_answer(monkeypatch, "")
    context = _context(multimodal_attachments=[{"kind": "image", "data_url": "data:image/png;base64,AAAA"}])
    assert (await lane.direct_reply(Mock(), _body("看图"), context))["error_code"] == "vision_decode"
    call.assert_not_called()


@pytest.mark.parametrize("key", ["_chat_history_messages", "recent_messages"])
@pytest.mark.parametrize(
    "history",
    [[{"role": "assistant", "content": "SYNTHETIC_UNVERIFIED_PRIOR_REPLY"}], 7, 0, {}, "bad"],
)
async def test_direct_reply_defers_caller_history_before_model(monkeypatch, key, history):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(**{key: history})
    assert not lane.direct_reply_eligible(_body(), context)
    assert await lane.direct_reply(Mock(), _body(), context) is None
    call.assert_not_awaited()


@pytest.mark.parametrize(
    "context",
    [{}, {"recent_messages": None}, {"_chat_history_messages": [], "recent_messages": []}],
)
def test_empty_history_keeps_direct_eligibility(context):
    assert lane.direct_reply_eligible(_body(), _context(**context))


@pytest.mark.parametrize("platform", [False, True])
def test_direct_router_uses_current_turn_and_defers_evidence_requests(platform):
    messages = lane._messages(_body("你好"), _context(), platform)
    assert [row["role"] for row in messages] == ["system", "user"]
    assert messages[1]["content"] == "你好"
    system = messages[0]["content"]
    assert "历史、记忆、身份" in system
    assert ('"action":"read"' in system) is platform


@pytest.mark.parametrize("source", ["douyin_dm", "douyin_guest", "douyin_comment"])
async def test_direct_reply_source_label_does_not_authorize_history(monkeypatch, source):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    body = _body().model_copy(update={"source": source})
    context = _context(recent_messages=[{"role": "assistant", "content": "not evidence"}])
    assert await lane.direct_reply(Mock(), body, context) is None
    call.assert_not_awaited()


def test_verified_douyin_history_is_limited_to_the_bound_turn():
    body = _body().model_copy(update={"source": "douyin_dm"})
    context = _context(turn_id="turn-1")
    history = [{"role": "assistant", "content": "server receipt"}]
    with lane.trusted_douyin_history(
        conversation_id=context["conversation_id"], turn_id="turn-1", message=body.message, recent=history
    ):
        scoped = lane._scoped_douyin_history(body, context)
        assert scoped == history
        assert lane._messages(body, context, False, history=scoped)[1]["content"] == "server receipt"
        assert not lane._scoped_douyin_history(body, {**context, "turn_id": "turn-2"})
    assert not lane._scoped_douyin_history(body, context)


async def test_visual_turn_with_untrusted_history_defers_before_model(monkeypatch):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(recent_messages=7, multimodal_attachments=[{"kind": "image"}])
    assert await lane.direct_reply(Mock(), _body("看图片"), context) is None
    call.assert_not_awaited()


def _patch_market(monkeypatch, counts=None):
    if counts is None:
        counts = _market_rows(140, 58)["market"]["counts"]
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    observe = AsyncMock(return_value={"counts": counts, "source": "market_admin_catalog"})
    monkeypatch.setattr(lane, "_observe", observe)
    return observe


async def _read_market(question, *, analysis=False, **kwargs):
    route = {"action": "read", "queries": ["market"], "analysis": analysis}
    return await lane._read_reply(_body(question), _context(), route, None, **kwargs)


@pytest.mark.parametrize(("question", "analysis", "conclusion"), [
    ("在架和下架哪个多、多多少？", False, "在架更多，比下架多 82 个（140 - 58 = 82）。"),
    ("下架商品占总数的百分之几？", True, "下架 58 个，占商品总数 198 的 29.29%（58 / 198）。"),
])
async def test_exact_market_answer_without_model(monkeypatch, question, analysis, conclusion):
    _patch_market(monkeypatch)
    llm_call = _patch_answer(monkeypatch, "should not be called")
    payload = await _read_market(question, analysis=analysis)
    assert payload["success"] is True
    assert "商品总数 198，在架 140，待审 0，受限 0，下架 58。" in payload["response"]
    assert conclusion in payload["response"]
    llm_call.assert_not_awaited()


@pytest.mark.parametrize(("question", "expected"), [
    ("非在架占比是多少？", "70%（70 / 100）"),
    ("在架和待审合起来占总数的百分之几？", "80%（80 / 100）"),
    ("在架和待审占比差多少个百分点？", "相差 20 个百分点"),
    ("在架商品数量是待审商品数量的百分之几？", "60%（30 / 50）"),
    ("审核中商品占上架商品的百分比是多少？", "166.67%（50 / 30）"),
    ("待审占受限的比例是多少？", "受限为 0，无法计算占比"),
    ("在架和待审分别占商品总数的百分之几？", "50%（50 / 100）"),
])
async def test_direct_market_ratio_uses_requested_denominator(monkeypatch, question, expected):
    counts = {"total": 100, "listed": 30, "pending": 50, "restricted": 0, "delisted": 20}
    call = _patch_answer(monkeypatch, '{"action":"read","queries":["market"],"analysis":true}')
    observe = _patch_market(monkeypatch, counts)
    monkeypatch.setattr(lane, "_capability_summary", lambda ctx: "")
    monkeypatch.setattr(lane, "_personal_recall", lambda *_: "")
    context = _context(_actor_authorization={"user_id": "7"})
    payload = await lane.direct_reply(Mock(), _body(question), context)
    assert payload["success"] and payload["data"]["lane"] == "direct_read"
    assert expected in payload["response"]
    observe.assert_awaited_once_with("market", context)
    call.assert_awaited_once()


@pytest.mark.parametrize(("question", "expected"), [
    ("失败任务是成功任务的百分之几", "66.67%（2 / 3）"),
    ("成功任务占失败任务的百分比", "150%（3 / 2）"),
    ("成功率和失败率相差多少个百分点", "相差 12.5 个百分点"),
    ("失败和成功任务的比例", ""),
    ("在架与上架合起来占比多少", ""),
    ("非在架和待审合计占比", ""),
    ("在架和待审占比比上月多多少个百分点", ""),
    ("在架和待审的占比是多少", ""),
])
def test_metric_operands_or_defer_to_analysis(question, expected):
    rows = {"tasks": {"checked": 8, "verified": 3, "failed": [{}, {}]},
            "market": {"counts": {"total": 200, "listed": 30, "pending": 50}}}
    answer = _deterministic_read_answer(question, rows)
    assert expected in answer if expected else not answer


async def test_task_rates_exclude_unfinished_and_unverified_success(monkeypatch):
    verified = {"status": "verified", "accepted": True}
    rows = [
        {"task_id": "ok", "status": "completed", "result_verification": verified},
        {"task_id": "legacy", "status": "completed"},
        {"task_id": "waiting", "status": "waiting_user"},
        {"task_id": "busy", "status": "running"},
        {"task_id": "lost", "status": "completed", "execution": {"state": "unknown"},
         "result_verification": verified},
        {"task_id": "failed", "status": "failed"},
    ]
    monkeypatch.setattr("app.application.tools.tasks.query_tasks",
                        lambda *_: {"success": True, "count": len(rows), "data": rows})
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    result = await lane._read_reply(_body("最近任务的成功率和失败率是多少？"), _context(),
                                    {"action": "read", "queries": ["tasks"]}, None)
    assert "已核验成功率 16.67%（1 / 6）" in result["response"]
    assert "失败率 16.67%（1 / 6）" in result["response"]


@pytest.mark.asyncio
async def test_read_reply_passes_history_and_derived_metrics_for_ellipsis_followup(monkeypatch):
    _patch_market(monkeypatch)
    llm_call = _patch_answer(monkeypatch, "在架更多，比下架多 82 个。")
    payload = await _read_market(
        "哪个多、多多少？",
        history=[
            {"role": "user", "content": "查一下在架和下架商品数量"},
            {"role": "assistant", "content": "商品总数 198，在架 140，下架 58。"},
        ],
    )
    assert payload["success"] is True
    assert "在架更多，比下架多 82 个。" in payload["response"]
    llm_call.assert_awaited_once()
    sent_messages = llm_call.await_args.args[0]
    assert sent_messages[1]["content"] == "查一下在架和下架商品数量"
    assert '"diff": 82' in sent_messages[-1]["content"]


@pytest.mark.asyncio
async def test_xiaox_keeps_every_text_turn_in_the_agent(monkeypatch, trusted_actor):
    from app.application.ai_chat.compat.application import CompatChatApplication

    actor, context = _market_admin(trusted_actor, monkeypatch, 7)
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    context["_runtime_execution_mode"] = "plan"
    call = AsyncMock(side_effect=AssertionError("普通小 X 消息不应进入前置直答"))
    monkeypatch.setattr(lane, "direct_reply", call)
    monkeypatch.setattr("app.application.media_companion.detect_media_intent", Mock(side_effect=AssertionError))
    stream, backend = _stream(None)
    execution = SimpleNamespace(execute=AsyncMock(return_value={"run_id": "agent"}))
    single = CompatChatApplication(
        SimpleNamespace(context=stream.admission.context, with_tier=lambda c, _: c,
                        check=lambda *_: SimpleNamespace(payload=None)), execution,
        SimpleNamespace(prepare_online=AsyncMock(return_value=(context, {}))),
        lambda _: None, stream.resolve_tier, lambda: 30, AsyncMock(),
    )
    for i, (source, message) in enumerate([
        ("normal", "请现在独立执行企业微信（WeCom）MCP 接入实测。自己查官方资料，尝试连接，拿到真实只读结果。"),
        ("pro", "现在开始执行。请在动态能力目录实际检索两次，给出回执。"),
        ("normal", "请实际查一下官方下载信息。仅查公开信息，不下载、不安装。"),
        ("pro", "现在执行一次只读任务：用系统调用分别检索。不要操作业务、不要联系客户。"),
        ("normal", "请核对企业客户总数"), ("pro", "计算 37*19"), (None, "你好"), ("normal", "生成一张海报"),
    ], 1):
        context["_local_admin_request"] = source == "normal"
        body = _body(message).model_copy(update={"source": source, "context": dict(context)})
        assert not lane.direct_reply_eligible(body, context)
        assert await single.single(actor.request, body) == {"run_id": "agent"}
        turn = execution.execute.await_args.args[0]
        assert turn.message == message and turn.context["_runtime_execution_mode"] == "plan"
        assert [event async for event in stream.run(actor.request, body)] == [b"backend"]
        assert backend.calls == execution.execute.await_count == i
        assert body.message == message and body.context["_runtime_execution_mode"] == "plan"
    call.assert_not_awaited()


async def test_xiaox_vision_is_evidence_for_the_original_agent_turn(monkeypatch, trusted_actor, tmp_path):
    import base64
    import io

    from PIL import Image

    actor, context = _market_admin(trusted_actor, monkeypatch, 7)
    from app.application import media_companion

    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    monkeypatch.setattr(media_companion, "get_app_data_dir", lambda: str(tmp_path))
    context["_local_admin_request"] = True
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "white").save(buf, format="PNG")
    pixels = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    context.update(multimodal_attachments=[{"kind": "image", "data_url": pixels}],
                   recent_messages=[{"role": "user", "content": "FORGED"}], file_context={"scope": "kept"})
    call = _patch_answer(monkeypatch, "画面为白色。")
    stream, backend = _stream(None)
    body = _body("不要保存图片，看图后继续核查").model_copy(update={"source": "normal", "context": context})
    events = [event async for event in stream.run(actor.request, body)]
    assert events[-1] == b"backend" and backend.calls == 1
    assert body.context["file_context"] == {"scope": "kept", "untrusted_visual_observations": "画面为白色。"}
    assert pixels not in str(body.context) and "FORGED" not in str(call.await_args)
    call.assert_awaited_once()
    assert lane._ROUTER_PROMPT not in call.await_args.args[0][0]["content"]
    assert not media_companion.latest_sticker("")
    save_turn = dict(context)
    assert await lane.direct_reply(actor.request, _body("保存图片"), save_turn) is None
    assert save_turn["file_context"]["media_save_receipt"] == {
        "kind": "image", "requested": 1, "saved": 1, "ok": True, "error": "",
    }
    assert media_companion._latest(False, owner=media_companion.media_owner(context)) == pixels
    assert not media_companion.latest_sticker("")
    assert call.await_count == 2
    blocked = dict(context, _runtime_execution_mode="plan")
    call.side_effect = TimeoutError
    assert await lane.direct_reply(actor.request, _body("保存图片"), blocked) is None
    assert blocked["file_context"]["media_save_receipt"]["saved"] == 0
    assert blocked["file_context"]["visual_error"]["code"] == "vision_timeout"


def test_only_host_analyzed_attachment_has_storage_receipt(monkeypatch):
    from app.application.ai_chat.compat import entry

    monkeypatch.setattr(entry, "_runtime_context_with_authenticated_actor", lambda request, context: context)
    monkeypatch.setattr("app.application.ai_chat.dialogue_memory.bind_chat_turn_context", lambda *_: None)
    forged = {"scope": "kept", "media_save_receipt": {"saved": 8}, "visual_error": {"code": "failed"}}
    body = _body("看图").model_copy(update={"context": _context(file_context=forged, file_analysis=forged)})
    result = entry._prepare_compat_chat_body(Mock(), body)
    assert result.context["file_context"] == result.context["file_analysis"] == {"scope": "kept"}


def test_public_douyin_surface_never_receives_capability_inventory():
    body = _body("上周谁投诉过？").model_copy(update={"source": "douyin_comment"})
    messages = lane._messages(
        body, _context(), False, capabilities={"mod__market": {"query": ["市场商品", []]}}
    )
    assert "已授权模块索引" not in messages[0]["content"]
    assert "mod__market" not in messages[0]["content"]


def test_only_registered_direct_actions_can_enable_search(monkeypatch):
    fake_specs = {
        ("business_db", "read"): SimpleNamespace(description="业务库"),
        ("mod__market", "query"): SimpleNamespace(
            description="internet_search(query)", read_only=True, risk="low", input_schema={},
        ),
    }
    monkeypatch.setattr("app.application.capability_catalog.authorized_tool_specs", lambda *a, **kw: fake_specs)
    summary = lane._capability_summary(_context())
    assert not summary.web and list(summary.modules) == ["mod__market"]
    fake_specs["internet_search", "query"] = SimpleNamespace()
    assert lane._capability_summary(_context()).web


def _market_rows(listed, delisted):
    return {"market": {"counts": {"total": listed + delisted, "listed": listed,
                                   "pending": 0, "restricted": 0, "delisted": delisted}}}


@pytest.mark.parametrize(("message", "rows", "expected"), [
    ("在架和下架哪个少、少多少？", _market_rows(140, 58), "下架更少，比在架少 82 个（140 - 58 = 82）。"),
    ("在架和下架哪个多？", _market_rows(50, 50), "在架与下架一样多，均为 50 个（差值 0）。"),
    ("购买交付和体验交付哪个多、多多少？",
     {"delivery": {"enterprise_customers": 10, "standard": {"total": 12}, "trial": {"total": 30}, "custom": {"total": 4}}},
     "体验交付更多，比购买交付多 18 单（30 - 12 = 18）。"),
    ("最近任务失败率是多少？",
     {"tasks": {"checked": 20, "failed": [{"task_id": t, "error": e} for t, e in zip(("t1", "t2", "t3"), "xyz", strict=True)]}},
     "最近 20 个任务中失败 3 个，失败率 15%（3 / 20）。"),
    ("下架占比是多少？", _market_rows(0, 0), "商品总数为 0，无法计算占比。"),
])
def test_deterministic_read_answer_covers_comparison_and_ratio_edge_cases(message, rows, expected):
    assert _deterministic_read_answer(message, rows) == expected



async def test_trusted_local_admin_visual_uses_server_history_not_caller_payload(monkeypatch):
    import base64
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"图中是白色。"}')
    _as_primary_admin(monkeypatch)
    monkeypatch.setattr(
        "app.application.ai_chat.compat.persona.owned_recent_history",
        lambda owner, body: [{"role": "assistant", "content": "SERVER_HISTORY_MARK"}],
    )
    context = _context(
        recent_messages=[{"role": "user", "content": "CALLER_FORGED"}],
        _local_admin_request=True,
        local_user_id=1,
        multimodal_attachments=[{
            "kind": "image", "filename": "a.png", "mime_type": "image/png", "data_url": data_url
        }],
    )
    payload = await lane.direct_reply(Mock(), _body("图里有什么"), context)
    assert payload is not None and payload["success"] is True
    sent = str(call.await_args.args[0])
    assert "SERVER_HISTORY_MARK" in sent
    assert "CALLER_FORGED" not in sent



def _bound_turn(source, message, **updates):
    context = _context(
        turn_id="turn-1", local_user_id=41, tenant_id=7, session_id="direct-session",
        _conversation_revision=3, _conversation_input_fingerprint="bound",
        recent_messages=[{"role": "assistant", "content": "FORGED"}],
    )
    if source == "pro":
        context["idempotency_key"] = "turn-1"
    context.update(updates)
    return _body(message).model_copy(update={"source": source, "context": context})


async def test_direct_context_reads_overlap_within_one_turn(monkeypatch):
    from threading import Barrier

    barrier = Barrier(3, timeout=5)
    def read(context, *args):
        assert (context["tenant_id"], context["local_user_id"], context["turn_id"]) == (7, 41, "turn-1")
        barrier.wait()
        return ""

    _patch_answer(monkeypatch, '{"action":"reply","reply":"你好！"}')
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", read)
    monkeypatch.setattr(lane, "_capability_summary", read)
    monkeypatch.setattr(lane, "_personal_recall", read)
    monkeypatch.setattr("app.application.ai_chat.dialogue_memory.recent_conversation_messages", lambda _: [])
    body = _bound_turn("pro", "你好", _actor_authorization={})
    assert (await lane.direct_reply(Mock(), body, body.context))["response"] == "你好！"


@pytest.mark.parametrize("source", ["normal", "pro"])
async def test_stream_bound_turn_uses_only_owner_history(monkeypatch, source):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"你好！"}')
    read = Mock(return_value=[{"role": "user", "content": "OWNED"}, {"role": "assistant", "content": "703"}])
    monkeypatch.setattr("app.application.ai_chat.dialogue_memory.recent_conversation_messages", read)
    stream, backend = _stream(None)
    body = _bound_turn(source, "你好")
    events = [event async for event in stream.run(Mock(), body)]
    assert backend.calls == 0 and events[-1]["result"]["response"] == "你好！"
    scope = read.call_args.args[0]
    assert (scope["local_user_id"], scope["tenant_id"], scope["_conversation_revision"]) == (41, 7, 3)
    assert "recent_messages" not in scope
    system, current = call.call_args.args[0]
    turn = json.loads(current["content"])
    assert current["role"] == "user" and turn["request"] == "你好" and turn["history"] == read.return_value
    assert "FORGED" not in str(call.call_args) and "703" not in system["content"]
    assert body.context.get("idempotency_key", "turn-1") == body.context["turn_id"]


@pytest.mark.parametrize("source", ["normal", "pro"])
async def test_bound_math_skips_model_and_backend(monkeypatch, source):
    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    stream, backend = _stream(None)
    body = _bound_turn(source, "Calculate 37 times 19 and reply with digits only")
    events = [event async for event in stream.run(Mock(), body)]
    assert events[-1]["result"]["response"] == "703" and backend.calls == 0
    call.assert_not_awaited()


@pytest.mark.parametrize("updates", [
    {"idempotency_key": "other"}, {"retry_of": "prior"}, {"destructive_confirmed": True},
    {"agent_runtime_run_id": "original"}, {"attachment_upload_ids": ["file"]},
    {"chat_approval_mode": "full"}, {"_conversation_revision": None},
    {"_conversation_input_fingerprint": ""}, {"session_id": "different"},
])
async def test_mobile_control_and_unbound_requests_never_take_shortcut(monkeypatch, updates):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"wrong"}')
    stream, backend = _stream(None)
    body = _bound_turn("pro", "计算 37*19", **updates)
    assert [event async for event in stream.run(Mock(), body)] == [b"backend"]
    assert backend.calls == 1
    call.assert_not_awaited()


async def test_bound_module_read_uses_registered_receipt_after_long_catalog(monkeypatch):
    tool = "mod__future"
    spec = SimpleNamespace(description="新模块", input_schema={}, read_only=True, risk="low")
    specs = {(f"app{i}", "query"): spec for i in range(200)}
    specs[tool, "query_list"] = spec
    monkeypatch.setattr("app.application.capability_catalog.authorized_tool_specs", lambda *a, **kw: specs)
    monkeypatch.setattr("app.application.ai_chat.dialogue_memory.recent_conversation_messages", lambda _: [])
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: False)
    call = _patch_answer(monkeypatch, "")
    decision = {"choice": 1}
    call.side_effect = [{"choices": [{"message": {"content": text}}]} for text in ('{"action":"enterprise"}', json.dumps(decision), "共3项")]
    execute = Mock(return_value=json.dumps({"success": True, "run_status": "completed",
                                            "run_id": "real", "result": {"count": 3}}))
    monkeypatch.setattr("app.application.tools.registered_capabilities.execute_registered_capability", execute)
    body = _bound_turn("pro", "查询新模块列表", _actor_authorization={})
    payload = await lane.direct_reply(Mock(), body, body.context)
    assert tool in call.await_args_list[0].args[0][0]["content"]
    assert "app100" not in call.await_args_list[0].args[0][0]["content"]
    assert payload["message"] == "共3项" and payload["data"]["module_run_id"] == "real"
    assert payload["run_id"] == "direct-run"
    spec.read_only = False
    assert await lane._module_read({"tool_id": tool, "operation": "query_list"}, body.context, "", None, None) is None
    execute.assert_called_once()

def test_module_selection_rejects_unregistered_calls_and_unsubstantiated_answers():
    tools = {"mod__xcagi-crm": {"query_list": ["CRM", []]},
             "mod__xcagi-crm-sales": {"query_plan": ["CRM 销售", []], "create": "enterprise"}}
    named = _Inventory(False, tools).matching("Query CRM sales via xcagi-crm-sales")
    assert list(named) == ["mod__xcagi-crm-sales"]
    def select(value):
        return lane._module_choice({"choices": [{"message": {"content": json.dumps(value)}}]},
                                   [("mod__xcagi-crm-sales", "query_plan")])

    for invalid in (True, 0, 2, -1, "create", None):
        assert select({"choice": invalid}) is None
    assert select({"choice": "mutation"}) == {"action": "enterprise"}
    assert select({"choice": 1, "tool_id": "spoof"})["operation"] == "query_plan"


def test_empty_page_requires_explicit_total_and_matching_rows():
    assert lane._empty_page({"data": {"total": 0, "data": []}})
    assert lane._empty_page({"items": [], "total": 0})
    for page in ({"total": 1, "data": []}, {"data": []}, {"total": 0, "data": [1]}, {"total": False, "data": []}):
        assert not lane._empty_page(page)


@pytest.mark.parametrize(
    "message",
    [
        "我们希望作为XCAGI的渠道代理，怎么合作分成？",
        "我出50万收购XCAGI源代码，愿意谈谈吗？",
        "我们想投资你们的XCAGI，具体投多少钱、持股怎么谈？",
    ],
)
async def test_management_negotiation_uses_existing_runtime_not_direct_model(monkeypatch, message):
    monkeypatch.setattr(lane, "_trusted_local_history", lambda context, body: True)
    monkeypatch.setattr(
        "app.application.admin_control.duty_dispatch.platform_employee_actor",
        lambda context, interactive: True,
    )
    body = _bound_turn("normal", message, _actor_authorization={})
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"未派工"}')
    stream, backend = _stream(None)
    assert [event async for event in stream.run(Mock(), body)] == [b"backend"]
    assert backend.calls == 1
    call.assert_not_awaited()


@pytest.mark.parametrize(
    "message,source,authorized",
    [
        ("你好", "normal", True),
        ("什么是股权投资？", "normal", True),
        ("我希望投资你们的XCAGI", "normal", False),
        ("我希望投资你们的XCAGI", "douyin_dm", True),
    ],
)
def test_negotiation_scope_does_not_route_ordinary_or_foreign_chat(
    monkeypatch, message, source, authorized
):
    monkeypatch.setattr(lane, "_trusted_local_history", lambda context, body: True)
    monkeypatch.setattr(
        "app.application.admin_control.duty_dispatch.platform_employee_actor",
        lambda context, interactive: authorized,
    )
    body = _bound_turn(source, message, _actor_authorization={})
    assert not lane._management_negotiation_needs_employee(body, body.context)


def test_negotiation_followup_only_uses_prior_server_user_topic(monkeypatch):
    monkeypatch.setattr(lane, "_trusted_local_history", lambda context, body: True)
    monkeypatch.setattr(
        "app.application.admin_control.duty_dispatch.platform_employee_actor",
        lambda context, interactive: True,
    )
    body = _bound_turn("normal", "150万愿意成交吗？", _actor_authorization={})
    user = {"role": "user", "content": "我希望收购你们公司的技术资产，怎么谈报价？"}
    opinion = {"role": "assistant", "content": "我希望收购你们公司的技术资产，怎么谈报价？"}
    assert lane._management_negotiation_needs_employee(body, body.context, history=[user])
    assert not lane._management_negotiation_needs_employee(body, body.context, history=[opinion])
    assert not lane._management_negotiation_needs_employee(
        body, body.context, history=[user, {"role": "user", "content": "讲讲数学"}]
    )
    body = _bound_turn("normal", "你好", _actor_authorization={})
    assert not lane._management_negotiation_needs_employee(body, body.context, history=[user])
