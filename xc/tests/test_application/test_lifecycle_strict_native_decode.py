"""Native qualification must not change the original strict receipt contract."""

import json
import sys
from unittest.mock import Mock

import pytest
from xcagi_core import strict_receipt_json_safe

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.task_lifecycle import TaskLifecycleRecord
from app.domain.task_lifecycle import control
from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@pytest.mark.parametrize(
    "payload",
    [
        '{"effects":["甲"],"history":[{"code":"正常","execution_count":0}]}',
        '{"history":[],"effects":[],"text":"\\ud83d\\ude00"}',
        '{"history":[],"effects":[],"a":18446744073709551615,"b":-9223372036854775808}',
        json.dumps({"history": [True, False, None, 0, -7], "effects": ["𐐷"], "nul": "a\0b"}),
        json.dumps({"history": [], "effects": [], "wide": {str(i): i for i in range(25)}}),
    ],
)
def test_qualified_original_json_uses_existing_native_decoder(monkeypatch, payload):
    assert strict_receipt_json_safe(payload)
    original = json.loads(payload)

    def reject_fallback(*_args):
        raise AssertionError("qualified original JSON should not invoke the compatibility parser")

    monkeypatch.setattr(control, "_unique_receipt_fields", reject_fallback)
    assert SessionBook.decode_body(payload, strict=True) == original


@pytest.mark.parametrize(
    "payload",
    [
        '{"history":[],"effects":[],"float":1.25}',
        '{"history":[],"effects":[],"large":18446744073709551616}',
        '{"history":[],"effects":[],"depth":' + "[" * 70 + "0" + "]" * 70 + "}",
        b'{"history":[],"effects":[]}',
    ],
)
def test_unsupported_but_valid_history_keeps_original_compatibility(monkeypatch, payload):
    assert not strict_receipt_json_safe(payload)

    legacy = Mock(wraps=control._legacy_receipt)
    monkeypatch.setattr(control, "_legacy_receipt", legacy)
    assert SessionBook.decode_body(payload, strict=True) == json.loads(payload)
    legacy.assert_called_once_with(payload)


@pytest.mark.parametrize(
    "payload",
    [
        '{"history":[],"effects":["original"],"\\u0065ffects":[]}',
        '{"history":[{"code":"before","\\u0063ode":"after"}],"effects":[]}',
        '{"history":[{"code":"\\ud800"}],"effects":[]}',
        '{"history":[{"code":"\ud800"}],"effects":[]}',
        '{"history":[],"effects":[],"overflow":1e309}',
        '{"history":[],"effects":[],"nan":NaN}',
        '{"history":[],"effects":[]} {}',
        b'{"history":[],"effects":["\xff"]}',
    ],
)
def test_ambiguous_and_invalid_receipts_remain_rejected(payload):
    assert not strict_receipt_json_safe(payload)
    with pytest.raises(TaskLifecycleError, match="审批原始回执无效"):
        SessionBook.decode_body(payload, strict=True)


@pytest.mark.parametrize("limit", [1000, 3000])
def test_deep_historical_receipt_retains_cpython_recursion_contract(limit, monkeypatch):
    payload = '{"history":[],"effects":[],"depth":' + "[" * 1100 + "0" + "]" * 1100 + "}"
    assert not strict_receipt_json_safe(payload)
    previous = sys.getrecursionlimit()

    def observe():
        try:
            return json.dumps(SessionBook.decode_body(payload, strict=True))
        except TaskLifecycleError as exc:
            return type(exc), str(exc), type(exc.__cause__), str(exc.__cause__)

    try:
        # A pytest runner can raise the interpreter limit. Compare the same
        # original CPython contract under a lower and a higher limit instead
        # of falsely treating our native depth boundary as a rejection gate.
        sys.setrecursionlimit(limit)
        with monkeypatch.context() as legacy:
            legacy.setattr(
                control, "queue_checked_receipt", lambda raw, native, decode, error: decode(raw)
            )
            expected = observe()
        assert observe() == expected
    finally:
        sys.setrecursionlimit(previous)


@pytest.mark.parametrize(
    "payload",
    ['{"history":{},"effects":[]}', '{"history":[],"effects":[" "]}', '{"history":[],"effects":1}'],
)
def test_native_syntax_does_not_replace_strict_history_and_effect_shape_gate(payload):
    assert strict_receipt_json_safe(payload)
    with pytest.raises(TaskLifecycleError):
        SessionBook.decode_body(payload, strict=True)


def test_sql_claim_cannot_consume_damaged_original_history_but_peer_remains_eligible(
    admission_sessions,
):
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    damaged = AgentRun(user_id="owner", message="damaged", status="queued")
    damaged.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    peer = AgentRun(user_id="peer", message="valid", status="queued")
    peer.metadata["runtime_context"] = {"tenant_id": "tenant-b"}
    queue.enqueue(damaged, priority=0)
    queue.enqueue(peer, priority=100)
    invalid = '{"history":[],"effects":["original"],"effects":[]}'
    valid = {
        "history": [{"at": "now", "code": "历史", "execution_count": i} for i in range(100)],
        "effects": [],
    }
    with admission_sessions.begin() as db:
        db.get(TaskLifecycleRecord, ("agent", "tenant-a", damaged.run_id)).body_json = invalid
        SessionBook(db).put("agent", "tenant-b", peer.run_id, valid)
    claimed = queue.claim("legitimate-worker", lease_seconds=60)
    assert claimed is not None and claimed.run_id == peer.run_id
    assert queue.get(damaged.run_id).execution_count == 0
    with admission_sessions() as db:
        assert (
            db.get(TaskLifecycleRecord, ("agent", "tenant-a", damaged.run_id)).body_json == invalid
        )
        actual = SessionBook(db).get("agent", "tenant-b", peer.run_id, strict=True)
        assert actual["history"][:100] == valid["history"]


def test_wide_duplicate_decoded_key_is_rejected_after_small_map_capacity():
    fields = ",".join(f'"k{i}":{i}' for i in range(20))
    payload = '{"history":[],"effects":[],"wide":{' + fields + ',"\\u006b0":99}}'
    assert not strict_receipt_json_safe(payload)
    with pytest.raises(TaskLifecycleError, match="审批原始回执无效"):
        SessionBook.decode_body(payload, strict=True)
