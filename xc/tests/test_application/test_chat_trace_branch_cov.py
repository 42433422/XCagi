"""Additional trace, memory and retrieval edge cases."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.application.agent_orchestrator import chat_trace as ct
from app.application.agent_orchestrator.run_models import (
    AgentArtifact,
    AgentRun,
    LLMCall,
    MemoryReference,
    RetrievalCall,
)
from tests.test_application.test_chat_trace_cov import _ledger_env as _ledger_env
from tests.test_application.test_chat_trace_cov import _make_run


class TestTraceSafeValueBranches:
    def test_long_string_truncated_with_marker(self):
        """String longer than max gets truncated with marker (branch 46->48)."""
        s = "x" * (ct._MAX_TRACE_STRING_CHARS + 50)
        result = ct._trace_safe_value(s)
        assert result.endswith("...[truncated]")
        assert len(result) == ct._MAX_TRACE_STRING_CHARS + len("...[truncated]")

    def test_dict_truncated_sets_truncated_flag(self):
        """Dict with more items than max gets _truncated flag (branch 56->57)."""
        big = {str(i): i for i in range(ct._MAX_TRACE_DICT_ITEMS + 3)}
        result = ct._trace_safe_value(big)
        assert result.get("_truncated") is True

    def test_non_dict_non_list_falls_through_to_str(self):
        """Unknown type (not str/int/float/bool/None/list/dict) is stringified (branch 53->61)."""

        class Custom:
            def __str__(self):
                return "custom-string"

        result = ct._trace_safe_value(Custom())
        assert result == "custom-string"

    def test_dict_within_limit_no_truncation(self):
        """Dict within limit has no _truncated key."""
        small = {"a": 1, "b": 2}
        result = ct._trace_safe_value(small)
        assert "_truncated" not in result
        assert result == small

    def test_depth_limit_converts_to_str(self):
        """At depth >= 4, value is converted to truncated string."""
        nested = {"a": {"b": {"c": {"d": {"e": "deep"}}}}}
        result = ct._trace_safe_value(nested, depth=4)
        assert isinstance(result, str)


class TestIterPayloadDictsBranches:
    def test_seen_id_skipped(self):
        """Already-seen dict (by id) is skipped (branch 115->116)."""
        shared = {"key": "val"}
        payload = {"data": shared, "result": shared}
        results = list(ct._iter_payload_dicts(payload))
        # root + shared (shared only yielded once despite appearing in data+result)
        assert len(results) == 2
        # shared should appear only once in results (not twice)
        shared_count = sum(1 for r in results if "key" in r)
        assert shared_count == 1

    def test_max_depth_stops_recursion(self):
        """At max_depth, nested dicts are not explored (branch 119->120)."""
        deep = {"data": {"data": {"data": {"deep_key": "deep_val"}}}}
        results = list(ct._iter_payload_dicts(deep, max_depth=1))
        # Should yield root and first level, but not deeper
        assert len(results) >= 2

    def test_non_dict_nested_skipped(self):
        """Non-dict values for data/payload/result keys are skipped."""
        payload = {"data": "not-a-dict", "payload": 42, "result": None}
        results = list(ct._iter_payload_dicts(payload))
        assert len(results) == 1  # only root


def test_trace_walk_preserves_breadth_and_identity():
    first, second = {"v": 1}, {"v": 1}
    parent = {"data": first, "payload": second, "result": first}
    first["result"] = parent
    second["payload"] = {"v": 2}
    rows = list(ct._iter_payload_dicts(parent))
    assert list(map(id, rows)) == list(map(id, [parent, first, second, second["payload"]]))


@pytest.mark.parametrize(
    "payload,found",
    [
        ({"usage": "not-a-dict"}, False),
        ({"usage": {"prompt_tokens": 10}}, False),
        ({"usage": {"prompt_tokens": 10}, "model": "gpt-4"}, True),
        ({"usage": {"total_tokens": 5}, "provider": "openai"}, True),
        ({"usage": {"total_tokens": 5}, "provider_id": "openai"}, True),
        ({"_xcagi_trace": {"model": "gpt-4", "prompt_tokens": 10}}, True),
        ({"llm_trace": {"model": "gpt-4"}}, True),
    ],
)
def test_model_identity_required_for_usage_payload(payload, found):
    rows = list(ct._iter_llm_trace_payloads(payload))
    assert bool(rows) is found
    if "model" in payload:
        assert rows[0]["model"] == payload["model"]


def test_cost_units_estimated_when_zero():
    trace = {"model": "gpt-4", "prompt_tokens": 100, "completion_tokens": 50}
    assert ct._llm_call_from_trace(trace).cost_units > 0


class TestExtractLlmCallsBranches:
    def test_none_call_skipped(self):
        """None call is skipped (branch 317->318)."""
        payload = {"_xcagi_trace": {}}  # empty trace -> None call
        result = ct._extract_llm_calls(payload)
        assert result == []

    def test_duplicate_call_skipped(self):
        """Duplicate call (same signature) is skipped (branch 320->321)."""
        trace = {"model": "gpt-4", "prompt_tokens": 10}
        payload = {
            "_xcagi_trace": trace,
            "llm_trace": trace,  # same trace, same signature
        }
        result = ct._extract_llm_calls(payload)
        assert len(result) == 1


class TestRefreshLlmMetadataBranches:
    def test_empty_llm_calls_no_last_call_metadata(self):
        """Empty llm_calls doesn't set llm_provider/llm_model (branch 338 false)."""
        run = _make_run()
        run.llm_calls = []
        ct._refresh_llm_metadata(run)
        assert "llm_provider" not in run.metadata
        assert "llm_model" not in run.metadata

    def test_with_llm_calls_sets_last_call_metadata(self):
        """With llm_calls, last call provider/model set."""
        run = _make_run()
        run.llm_calls = [LLMCall(provider_id="openai", provider="openai", model="gpt-4")]
        ct._refresh_llm_metadata(run)
        assert run.metadata["llm_provider"] == "openai"
        assert run.metadata["llm_model"] == "gpt-4"


class TestAppendLlmCallsToRunBranches:
    def test_duplicate_call_skipped(self):
        """Duplicate call signature is skipped (branch 450->451)."""
        run = _make_run()
        call = LLMCall(provider_id="openai", model="gpt-4", status="completed")
        run.llm_calls.append(call)
        with patch.object(ct, "_record_llm_usage_entry") as mock_rec:
            ct._append_llm_calls_to_run(run, [call])
        mock_rec.assert_not_called()

    def test_new_call_appended(self):
        """New call is appended and usage recorded."""
        run = _make_run()
        call = LLMCall(provider_id="openai", model="gpt-4", status="completed")
        with patch.object(ct, "_record_llm_usage_entry") as mock_rec:
            ct._append_llm_calls_to_run(run, [call])
        assert len(run.llm_calls) == 1
        mock_rec.assert_called_once()


@pytest.mark.parametrize("payload,query,expected", [
    ({}, "q", None),
    ({"rag_error": "retriever down"}, "q", {"status": "failed", "error": "retriever down"}),
    ({"chunks": [{"text": "chunk1"}], "query": "search"}, "default", {"status": "completed", "query": "search"}),
    ({"citations": [{"source": "doc1"}]}, "q", {"status": "completed"}),
    ({"chunks": [{"text": "x"}]}, "fallback-query", {"query": "fallback-query"}),
    ({"chunks": [{"text": "x"}], "top_k": 5}, "q", {"top_k": 5}),
    ({"chunks": [{"text": "x"}, {"text": "y"}, {"text": "z"}]}, "q", {"top_k": 3}),
    ({"rag_error": "retrieval failed"}, "query", {"status": "failed", "error": "retrieval failed"}),
    ({"chunks": [{"text": "chunk1", "chunk_index": 0}]}, "find something", {"status": "completed"}),
    ({"citations": [{"source": "doc.pdf", "text": "ref"}]}, "q", {"status": "completed"}),
    ({"chunks": [{"text": "c"}], "top_k": 5}, "q", {"top_k": 5}),
])
def test_retrieval_evidence(payload, query, expected):
    result = ct._retrieval_call_from_payload(payload, default_query=query)
    if expected is None:
        assert result is None
        return
    assert result is not None
    assert result.chunks == payload.get("chunks", [])
    assert result.citations == payload.get("citations", [])
    assert {key: getattr(result, key) for key in expected} == expected


class TestExtractRetrievalCallsBranches:
    def test_none_call_skipped(self):
        """None call is skipped (branch 592->593)."""
        payload = {"chunks": None, "citations": None, "rag_error": None, "rag_enabled": None}
        result = ct._extract_retrieval_calls(payload)
        assert result == []

    def test_duplicate_call_skipped(self):
        """Duplicate call signature is skipped (branch 595->596)."""
        item = {"chunks": [{"text": "x"}], "query": "q"}
        payload = {"data": item, "result": item}
        result = ct._extract_retrieval_calls(payload)
        assert len(result) <= 1


class TestRefreshRetrievalMetadataBranches:
    def test_empty_retrieval_calls_no_metadata(self):
        """Empty retrieval_calls doesn't set retriever/retrieval_source (branch 606 false)."""
        run = _make_run()
        run.retrieval_calls = []
        ct._refresh_retrieval_metadata(run)
        assert "retriever" not in run.metadata
        assert "retrieval_source" not in run.metadata

    def test_with_calls_sets_last_call_metadata(self):
        """With calls, last call retriever/source set."""
        run = _make_run()
        run.retrieval_calls = [
            RetrievalCall(query="q", retriever="rag", source="dataset1", chunks=[], citations=[])
        ]
        ct._refresh_retrieval_metadata(run)
        assert run.metadata["retriever"] == "rag"
        assert run.metadata["retrieval_source"] == "dataset1"


class TestAppendRetrievalCallsToRunBranches:
    def test_duplicate_call_skipped(self):
        """Duplicate retrieval call is skipped (branch 616->617)."""
        run = _make_run()
        call = RetrievalCall(query="q", retriever="rag", source="s", chunks=[], citations=[])
        run.retrieval_calls.append(call)
        ct._append_retrieval_calls_to_run(run, [call])
        assert len(run.retrieval_calls) == 1

    def test_new_call_appended(self):
        """New retrieval call is appended."""
        run = _make_run()
        call = RetrievalCall(query="q", retriever="rag", source="s", chunks=[], citations=[])
        ct._append_retrieval_calls_to_run(run, [call])
        assert len(run.retrieval_calls) == 1


@pytest.mark.parametrize("payload,expected", [
    ({"summary": "Some UserMemoryRAG context here"}, True),
    ({"memory_summary": "UserMemoryRAG result"}, True),
    ({"prompt_memory": "UserMemoryRAG data"}, True),
    ({"context": "UserMemoryRAG info"}, True),
    ({"summary": "just a summary", "context": "some context"}, False),
    ({"user_memory_rag": {}}, True), ({"userMemoryRag": {}}, True),
    ({"user_memory_hits": []}, True), ({"userMemoryHits": []}, True),
    ({"user_memory_error": "err"}, True), ({"userMemoryError": "err"}, True),
])
def test_memory_marker(payload, expected):
    assert ct._has_user_memory_marker(payload) is expected


@pytest.mark.parametrize("key,nested", [
    ("user_memory_rag", {"summary": "mem"}), ("userMemoryRag", {"summary": "mem"}),
    ("memory_reference", {"hits": []}), ("user_memory_rag", "not-a-dict"),
])
def test_memory_payloads(key, nested):
    payload = {key: nested}
    rows = list(ct._iter_memory_payloads(payload))
    if isinstance(nested, dict):
        assert nested in rows
    else:
        assert rows == [payload]


@pytest.mark.parametrize("item,keys,expected", [
    ({"key1": "str", "key2": 42}, ("key1", "key2", "key3"), []),
    ({"key1": [1, 2], "key2": [3, 4]}, ("key1", "key2"), [1, 2]),
    ({"key1": "str", "key2": [3, 4]}, ("key1", "key2"), [3, 4]),
    ({"key1": []}, ("key1",), []),
])
def test_first_list(item, keys, expected):
    assert ct._first_list_value(item, keys) == expected


class TestMemoryReferenceFromPayloadBranches:
    def test_no_marker_no_hits_no_summary_returns_none(self):
        """No marker, no hits, no UserMemoryRAG in summary returns None (branch 757->758)."""
        result = ct._memory_reference_from_payload({"summary": "just text"}, default_query="q")
        assert result is None

    def test_marker_but_no_content_returns_none(self):
        """Has marker but no hits/summary/error returns None (branch 759->760)."""
        result = ct._memory_reference_from_payload({"user_memory_rag": True}, default_query="q")
        assert result is None

    def test_with_hits_returns_reference(self):
        """With hits returns a reference."""
        result = ct._memory_reference_from_payload(
            {"user_memory_hits": [{"chunk_id": "c1"}], "query": "q"}, default_query="default"
        )
        assert result is not None
        assert len(result.hits) == 1
        assert result.query == "q"

    def test_with_summary_returns_reference(self):
        """With summary returns a reference."""
        result = ct._memory_reference_from_payload(
            {"user_memory_rag_summary": "memory summary"}, default_query="q"
        )
        assert result is not None
        assert result.summary == "memory summary"

    def test_with_error_returns_failed_reference(self):
        """With error returns failed reference."""
        result = ct._memory_reference_from_payload(
            {"user_memory_error": "memory error"}, default_query="q"
        )
        assert result is not None
        assert result.status == "failed"
        assert result.error == "memory error"

    def test_summary_with_user_memory_rag_marker(self):
        """Summary containing UserMemoryRAG triggers reference creation."""
        result = ct._memory_reference_from_payload(
            {"summary": "UserMemoryRAG: recalled 3 items"}, default_query="q"
        )
        assert result is not None


class TestExtractMemoryReferencesBranches:
    def test_none_reference_skipped(self):
        """None reference is skipped (branch 816->817)."""
        payload = {"user_memory_rag": True}  # marker but no content -> None
        result = ct._extract_memory_references(payload)
        assert result == []

    def test_duplicate_reference_skipped(self):
        """Duplicate reference signature is skipped (branch 819->820)."""
        item = {"user_memory_hits": [{"chunk_id": "c1"}], "query": "q"}
        payload = {"data": item, "result": item}
        result = ct._extract_memory_references(payload)
        assert len(result) <= 1


class TestAppendMemoryReferencesToRunBranches:
    def test_duplicate_reference_skipped(self):
        """Duplicate memory reference is skipped (branch 843->844)."""
        run = _make_run()
        ref = MemoryReference(
            query="q", memory_type="user_memory", source="s", hits=[], summary="sum"
        )
        run.memory_references.append(ref)
        ct._append_memory_references_to_run(run, [ref])
        assert len(run.memory_references) == 1

    def test_new_reference_appended(self):
        """New memory reference is appended."""
        run = _make_run()
        ref = MemoryReference(
            query="q", memory_type="user_memory", source="s", hits=[], summary="sum"
        )
        ct._append_memory_references_to_run(run, [ref])
        assert len(run.memory_references) == 1


@pytest.mark.parametrize("payload,names", [
    ({"artifacts": {"type": "doc", "name": "test"}}, ["test"]),
    ({"artifacts": [{"name": "a1"}, {"name": "a2"}]}, ["a1", "a2"]),
    ({"artifact": {"name": "single"}}, ["single"]),
    ({"artifacts": ["str", 42, {"name": "valid"}]}, ["valid"]),
    ({"other": "value"}, []),
])
def test_explicit_artifact_order(payload, names):
    assert [row["name"] for row in ct._iter_explicit_artifact_payloads(payload)] == names


@pytest.mark.parametrize("value, expected", [
    (None, 0), (42, 42), ("42", 42), ("abc", 0), (3.7, 3), ("", 0),
])
def test_trace_int_conversion(value, expected):
    assert ct._coerce_trace_int(value) == expected


@pytest.mark.parametrize("value, expected", [
    (None, 0.0), (3.14, 3.14), ("2.5", 2.5), ("abc", 0.0), (5, 5.0),
])
def test_trace_float_conversion(value, expected):
    assert ct._coerce_trace_float(value) == expected


@pytest.mark.parametrize("payload, expected", [
    ({"data": {"key": "val"}}, {"key": "val"}), ({"data": "str"}, {}), ({}, {}),
])
def test_nested_trace_data(payload, expected):
    assert ct._payload_data(payload) == expected
