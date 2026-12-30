"""测试 :mod:`app.application.agent_orchestrator.context_window_manager` 的单元测试。

覆盖场景（遵循 ``.trae/rules/test-coverage-90-prompt.md`` 铁律 3）：

- happy path：noop / summarize 与拒绝超预算
- 空值 / None：``None`` messages、空列表
- 边界值：恰好等于阈值、恰好等于 recent_keep
- 异常路径：摘要 LLM 失败、无 provider、空 result、无 choices、空 content
- 并发：多用户并发无竞态
- 记账：摘要调用独立 LLMCall、noop 不产生 LLMCall、metadata 正确
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.application.agent_orchestrator.context_window_manager import (
    ContextCompressionResult,
    ContextWindowExceeded,
    ContextWindowManager,
    get_context_window_manager,
    reset_context_window_manager,
    summary_fingerprint,
)


def _summary_manager():
    return ContextWindowManager(token_budget=800, recent_keep=2, summarize_threshold=3)


@pytest.fixture(autouse=True)
def _isolated_cwm_ledger(tmp_path, monkeypatch):
    """隔离账本 + 重置 CWM 单例，避免污染其他测试。"""
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "model_usage_ledger.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.delenv("MODEL_USAGE_WALLET_REQUIRED", raising=False)
    reset_context_window_manager()
    yield
    reset_context_window_manager()


def _make_provider() -> MagicMock:
    mock = MagicMock()
    mock.provider_id = "openai_compatible"
    mock.model_name = "xcauto-summarizer"
    mock._adapter = SimpleNamespace(provider_name="xcauto", model_name=mock.model_name)
    mock.chat_completion = AsyncMock(return_value={
        "choices": [{"message": {"content": "这是对话摘要"}}],
        "model": mock.model_name,
        "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
    })
    return mock


def _make_messages(count: int) -> list[dict[str, str]]:
    return [
        {
            "role": "user",
            "content": f"这是第 {i} 条测试消息，包含足够长的内容用于触发上下文压缩和摘要功能验证。" * 3,
        }
        for i in range(count)
    ]


@pytest.mark.asyncio
class TestCompressNoop:
    @pytest.mark.parametrize("count", [None, 0, 3, 5, 12])
    async def test_unmodified_window(self, count):
        messages = None if count is None else _make_messages(count)
        manager = (
            ContextWindowManager(token_budget=8000, recent_keep=6, summarize_threshold=12)
            if count else ContextWindowManager()
        )
        result = await manager.compress(messages, user_id="u1")
        assert result.strategy == "noop"
        assert result.messages == (messages or [])
        assert result.pre_message_count == result.post_message_count == (count or 0)
        assert result.tokens_saved == 0
        assert result.summary_llm_call is None

    async def test_disabled_compression_cannot_disable_budget(self) -> None:
        """Disabling compression must not bypass the hard context budget."""
        m = ContextWindowManager(
            token_budget=100, recent_keep=2, summarize_threshold=3, enabled=False
        )
        msgs = _make_messages(20)
        with pytest.raises(ContextWindowExceeded):
            await m.compress(msgs, user_id="u1")


async def _compress_with_provider(manager, messages, provider, **options):
    with patch("app.infrastructure.llm.providers.registry.get_active_provider", return_value=provider):
        return await manager.compress(messages, user_id="u1", provider=provider, **options)


class TestCompressSummarize:
    """``compress`` summarize 策略测试。"""

    @pytest.mark.asyncio
    async def test_compress_message_count_alone_never_triggers_paid_summary(self) -> None:
        """Many messages below the token budget remain unchanged without extra I/O."""
        m = ContextWindowManager(token_budget=8000, recent_keep=2, summarize_threshold=3)
        provider = _make_provider()
        msgs = _make_messages(6)
        r = await _compress_with_provider(m, msgs, provider)
        assert r.strategy == "noop"
        assert r.messages == msgs
        assert r.summary_llm_call is None
        provider.chat_completion.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("finish_reason", ["stop", "end_turn", "stop_sequence"])
    async def test_compress_over_token_budget_triggers_summarize(self, finish_reason) -> None:
        """token 超预算 → 触发摘要（即使消息数 ≤ 阈值）。"""
        m = ContextWindowManager(token_budget=700, recent_keep=2, summarize_threshold=100)
        provider = _make_provider()
        provider.chat_completion.return_value["choices"][0]["finish_reason"] = finish_reason
        msgs = _make_messages(5)
        r = await _compress_with_provider(m, msgs, provider)
        assert r.strategy == "summarize"
        assert r.tokens_saved > 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["system", "developer"])
    async def test_compress_preserves_system_prompt(self, role) -> None:
        """system 消息永不裁剪。"""
        m = _summary_manager()
        provider = _make_provider()
        msgs = [
            {"role": "system", "content": "你是助手"},
            {"role": role, "content": "额外系统指令"},
            *_make_messages(6),
        ]
        r = await _compress_with_provider(m, msgs, provider)
        # 2 system + 1 summary + 2 recent = 5
        assert r.post_message_count == 5
        assert r.messages[:2] == msgs[:2]
        assert [m["role"] for m in r.messages[2:]] == ["user"] * 3
        assert "这是对话摘要" in r.messages[2]["content"]
        assert r.messages[3:] == msgs[-2:]

    @pytest.mark.asyncio
    async def test_compress_preserves_recent_messages(self) -> None:
        """recent_keep 条最近消息永不裁剪。"""
        m = ContextWindowManager(token_budget=800, recent_keep=3, summarize_threshold=5)
        provider = _make_provider()
        msgs = _make_messages(10)
        r = await _compress_with_provider(m, msgs, provider)
        # 最后 3 条应在结果中
        result_contents = [m["content"] for m in r.messages]
        assert any("第 9 条" in c for c in result_contents)
        assert any("第 8 条" in c for c in result_contents)
        assert any("第 7 条" in c for c in result_contents)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("trace_id", [None, "trace-abc", "trace-xyz-123"])
    async def test_compress_records_summary_as_separate_llm_call(self, trace_id) -> None:
        provider = _make_provider()
        options = {"trace_id": trace_id} if trace_id else {}
        r = await _compress_with_provider(_summary_manager(), _make_messages(6), provider, **options)
        assert r.summary_llm_call is not None
        call = r.summary_llm_call
        assert call.status == "completed"
        assert call.model == "xcauto-summarizer"
        assert call.provider_id == "openai_compatible"
        assert call.provider == "xcauto"
        assert call.prompt_tokens == 50
        assert call.completion_tokens == 20
        assert call.total_tokens == 70
        assert call.latency_ms > 0
        assert call.metadata["source"] == "context_window_manager.summarize"
        assert call.metadata["trace_id"] == (trace_id or "")
        assert call.metadata["user_id"] == "u1"
        assert r.summary_covered_count == 4
        sent = provider.chat_completion.call_args.kwargs["messages"][0]["content"]
        assert call.metadata["input_message_count"] == sent.count("<message type=")

    @pytest.mark.asyncio
    async def test_compress_records_usage_to_ledger(self) -> None:
        """摘要调用记账到 model_usage_ledger。"""
        from app.infrastructure.billing.model_usage import (
            list_model_usage_entries,
            model_usage_database_path,
        )

        await _compress_with_provider(_summary_manager(), _make_messages(6), _make_provider())

        assert model_usage_database_path().exists()
        entries = list_model_usage_entries()
        summary_entries = [
            e for e in entries if e.get("source") == "context_window_manager.summarize"
        ]
        assert len(summary_entries) >= 1
        entry = summary_entries[0]
        assert entry["model"] == "xcauto-summarizer"
        assert entry["total_tokens"] == 70


class TestCompressionFailure:
    """Failed summaries never hide their source prefix or advance coverage."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        [
            RuntimeError("timeout"),
            None,
            {"choices": []},
            {"choices": [{"message": {"content": ""}}]},
            *[
                {
                    "choices": [
                        {"finish_reason": reason, "message": {"content": "非空但未完成的摘要"}}
                    ]
                }
                for reason in ("length", "content_filter", "tool_calls", None)
            ],
        ],
    )
    async def test_summary_failure_rejects_without_mutating_history(self, answer):
        manager = _summary_manager()
        provider = _make_provider()
        if isinstance(answer, Exception):
            provider.chat_completion.side_effect = answer
        else:
            provider.chat_completion.return_value = answer
        messages = _make_messages(8)
        original = [dict(row) for row in messages]
        context = SimpleNamespace(
            conversation_history=original,
            summary="先前完整摘要",
            summary_covered_until=1,
            summary_fingerprint=summary_fingerprint(original[:2]),
        )
        saved = (context.summary, context.summary_covered_until, context.summary_fingerprint)
        with pytest.raises(ContextWindowExceeded):
            await manager.compress(messages, user_id="u1", provider=provider, context=context)
        assert provider.chat_completion.await_count == 1
        assert messages == original
        assert (
            context.summary,
            context.summary_covered_until,
            context.summary_fingerprint,
        ) == saved

    @pytest.mark.asyncio
    async def test_missing_provider_rejects_without_losing_history(self):
        manager = _summary_manager()
        with patch(
            "app.infrastructure.llm.providers.registry.get_active_provider", return_value=None
        ):
            with pytest.raises(ContextWindowExceeded):
                await manager.compress(_make_messages(6), user_id="u1")


class TestCompressConcurrency:
    """并发测试。"""

    @pytest.mark.asyncio
    async def test_compress_concurrent_users_no_race(self) -> None:
        """多用户并发无竞态。"""
        from app.infrastructure.llm.providers import registry

        m = _summary_manager()
        provider = _make_provider()
        original_provider_resolver = registry.get_active_provider

        async def run_one(user_id: str) -> str:
            msgs = _make_messages(6)
            r = await m.compress(msgs, user_id=user_id, provider=provider)
            return r.strategy

        tasks = [run_one(f"u{i}") for i in range(10)]
        # One patch owns the whole concurrent interval; overlapping task-local
        # patches can restore another task's mock after the real resolver.
        with patch.object(registry, "get_active_provider", return_value=provider):
            results = await asyncio.gather(*tasks, return_exceptions=True)
        assert registry.get_active_provider is original_provider_resolver
        for r in results:
            assert not isinstance(r, Exception), f"concurrent compress failed: {r}"
            assert r == "summarize"


class TestSingleton:
    """单例 + 环境变量配置测试。"""

    def test_get_context_window_manager_returns_singleton(self) -> None:
        """get_context_window_manager 返回同一实例。"""
        reset_context_window_manager()
        m1 = get_context_window_manager()
        m2 = get_context_window_manager()
        assert m1 is m2

    def test_reset_context_window_manager_clears_singleton(self) -> None:
        """reset 后获取新实例。"""
        m1 = get_context_window_manager()
        reset_context_window_manager()
        m2 = get_context_window_manager()
        assert m1 is not m2

    def test_singleton_reads_env_vars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """单例从环境变量读取配置。"""
        monkeypatch.setenv("FHD_CONTEXT_WINDOW_TOKEN_BUDGET", "12345")
        monkeypatch.setenv("FHD_CONTEXT_WINDOW_RECENT_KEEP", "8")
        monkeypatch.setenv("FHD_CONTEXT_WINDOW_SUMMARIZE_THRESHOLD", "20")
        reset_context_window_manager()
        m = get_context_window_manager()
        assert m.token_budget == 12345

    def test_singleton_disabled_via_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``FHD_CONTEXT_WINDOW_MANAGER_ENABLED=0`` 禁用。"""
        monkeypatch.setenv("FHD_CONTEXT_WINDOW_MANAGER_ENABLED", "0")
        m = ContextWindowManager()
        assert m.enabled is False

    @pytest.mark.asyncio
    async def test_disabled_manager_still_enforces_token_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An environment toggle cannot disable the provider safety boundary."""
        monkeypatch.setenv("FHD_CONTEXT_WINDOW_MANAGER_ENABLED", "0")
        m = _summary_manager()
        msgs = _make_messages(20)
        with pytest.raises(ContextWindowExceeded):
            await m.compress(msgs, user_id="u1")


class TestContextCompressionResult:
    """``ContextCompressionResult`` dataclass 测试。"""

    def test_default_values(self) -> None:
        """默认值正确。"""
        r = ContextCompressionResult()
        assert r.messages == []
        assert r.strategy == "noop"
        assert r.pre_message_count == 0
        assert r.post_message_count == 0
        assert r.pre_estimated_tokens == 0
        assert r.post_estimated_tokens == 0
        assert r.tokens_saved == 0
        assert r.summary_llm_call is None
        assert r.compression_latency_ms == 0.0


@pytest.mark.asyncio
async def test_summary_cancellation_signal_survives_langchain_error_text():
    from app.infrastructure.chat_stream_lifetime import StreamStopped

    manager, provider = ContextWindowManager(token_budget=800), _make_provider()
    stopped = StreamStopped()
    provider.chat_completion.side_effect = stopped
    with pytest.raises(StreamStopped) as error:
        await manager._summarize_messages(
            to_summarize=[{"role": "user", "content": "原历史必须保留"}],
            user_id="u1",
            trace_id="cancel",
            provider=provider,
            budget=800,
            max_tokens=40,
        )
    assert error.value is stopped and provider.chat_completion.await_count == 1
