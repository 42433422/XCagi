"""Owned conversation history and summary persistence outside retired planning."""

import json
import time

import pytest

from app.application.ai_chat import dialogue_memory as memory


def long_history(count=180):
    return [
        {
            "role": "user" if index % 2 == 0 else "assistant",
            "content": (f"FACT_{index} " if index in {0, 85} else f"ROW_{index} ") + "中" * 100,
            "at": time.time(),
            "turn_id": str(index // 2),
        }
        for index in range(count)
    ]


@pytest.mark.parametrize("turn_count", [100, 220])
def test_conversation_history_preserves_full_owned_transcript_once(monkeypatch, turn_count):
    rows = long_history(turn_count * 2)
    for index, row in enumerate(rows):
        row["content"] = f"EXACT_MESSAGE_{index:04d}"
    monkeypatch.setattr(
        memory,
        "_read",
        lambda *_: {
            "turns": [{"role": "assistant", "content": "STALE_LOCAL_ONLY"}],
            "summary": None,
        },
    )
    request_context = {
        "local_user_id": 1,
        "tenant_id": "tenant",
        "session_id": "full-transcript",
        "_chat_evidence_authorized": True,
        "_chat_history_messages": rows,
    }
    history = memory.conversation_history_messages(request_context)
    assert history == [{"role": row["role"], "content": row["content"]} for row in rows]
    wire = json.dumps(history, ensure_ascii=False)
    assert "STALE_LOCAL_ONLY" not in wire
    assert all(wire.count(row["content"]) == 1 for row in rows)


def test_conversation_history_rejects_stale_sql_snapshot_before_projection(monkeypatch):
    from app.domain.shared_services.conversation_service import ConversationRevisionError

    monkeypatch.setattr(memory, "_read", lambda *_: {"turns": [], "revision": 4})
    context = {
        "local_user_id": 1,
        "session_id": "recalled",
        "_chat_evidence_authorized": True,
        "_chat_history_source": "sql",
        "_chat_history_revision": 3,
        "_chat_history_messages": [{"role": "user", "content": "RECALLED_FACT"}],
    }
    with pytest.raises(ConversationRevisionError):
        memory.conversation_history_messages(context)


@pytest.mark.parametrize("count", [60, 120, 121, 240])
def test_old_excerpt_cache_never_discards_unsummarized_middle_or_120_boundary(count):
    rows = long_history(count)
    rows[count // 2]["content"] = "MIDDLE_ORIGINAL_FACT"
    legacy = {
        "text": "only the start",
        "count": count - 12,
        "fingerprint": memory._turns_fingerprint(rows[:-12]),
    }
    messages = memory._model_messages({"turns": rows, "summary": legacy}, "")
    assert "MIDDLE_ORIGINAL_FACT" in json.dumps(messages)
    assert len(messages) == count + 1
    assert memory._build_summary(rows, legacy) is None


@pytest.mark.parametrize("status", ["failed", "blocked", "unknown"])
def test_host_failure_is_not_replayed_as_a_native_assistant_answer(status):
    from app.application.ai_chat.chat_evidence import _history_row_content

    ids = {"run_id": "run-one", "turn_id": "turn-one"}
    meta = {
        "business_harness": {**ids, "recall_bound": True, "conversation_key": "room"},
        "summary": {**ids, "action": "runtime_reply", "success": False, "status": status},
    }
    row = {"role": "assistant", "content": "arbitrary display text", "metadata": json.dumps(meta)}
    assert _history_row_content(row, "room") is None
    assert _history_row_content({**row, "role": "user"}, "room") == row["content"]
    meta["summary"].update(success=True, status="completed")
    assert _history_row_content({**row, "metadata": json.dumps(meta)}, "room") == row["content"]
