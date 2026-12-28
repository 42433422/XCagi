"""Malformed persisted context facts remain unknown without aborting projection."""

import json

import pytest

from app.domain.task_lifecycle.native_context import frozen_context_fields, request_context_capacity

ROUTE = "a" * 64
GATEWAYS = [("responses", False), ("market", True), ("litellm", True)]


def frozen(native, body):
    return frozen_context_fields(ROUTE, 5000, {"generation": 1, "_native_context_config": native}, body)


@pytest.mark.parametrize("native", [None, [], [1], "legacy", 42, True])
def test_non_mapping_native_context_config_is_unknown(native):
    assert frozen(native, {"input": "text"}) == {
        "_context_window": 5000, "_context_compact_at": None, "_context_input_kind": "text",
    }


@pytest.mark.parametrize("generation,window,expected", [
    (1, 5000, 4000), (True, 5000, None), (1.0, 5000, None),
    (1, 5000.0, None), (2, 5000, None), (1, 6000, None),
])
def test_native_context_binding_requires_integer_facts(generation, window, expected):
    native = {"route_identity": ROUTE, "generation": generation, "window": window, "compact_at": 4000}
    assert frozen(native, {"input": "text"})["_context_compact_at"] == expected


@pytest.mark.parametrize("kind", [
    [], {}, ["input_text"], {"type": "input_text"}, None, True, 1, "input_image", "input_text", "output_text",
])
def test_context_input_part_type_is_classified_without_raising(kind):
    parts = [{"type": "input_text", "text": "first"}, {"type": kind, "text": "second"}]
    assert frozen({}, {"input": [{"content": parts}]}) == {
        "_context_window": 5000, "_context_compact_at": None,
        "_context_input_kind": "text" if kind in ("input_text", "output_text") else "mixed_or_unknown",
    }


def receipt(kind, verified, attempt=1, count=12, window=5000):
    return {
        **({"attempt": attempt} if attempt is not None else {}),
        "state": "completed", "model_identity_verified": True, "gateway_kind": kind,
        "gateway_attempts_verified": verified, "route_identity": ROUTE,
        "_context_window": window, "_context_input_kind": "text",
        "_context_input_receipt": {"basis": "responses.usage.input_tokens", "count": count, "observed_at": 2},
        "usage": {"prompt_tokens": count, "completion_tokens": 1, "total_tokens": count + 1},
    }


def check_projection(row, valid, request_id="original"):
    raw = json.dumps({request_id: row}, ensure_ascii=False, sort_keys=True)
    stored = json.loads(raw)
    key, request = next(iter(stored.items()))
    result = request_context_capacity(key, request)
    assert json.dumps(stored, ensure_ascii=False, sort_keys=True) == raw
    attempt = row.get("attempt")
    assert result == {
        "scope": "last_execution_request", "unit": "tokens", "request_id": key,
        "attempt": attempt if type(attempt) is int and attempt > 0 else None,
        "route_identity": ROUTE, "window_capacity": 5000,
        "auto_compact_at": row.get("_context_compact_at"), "current_remaining": None,
        "status": "observed" if valid else "unknown", "recent_input": 12 if valid else None,
        "recent_input_ratio": 0.0024 if valid else None, "observed_at": 2 if valid else None,
        "usage_basis": "responses.usage.input_tokens" if valid else None,
    }


@pytest.mark.parametrize("kind,verified,valid", [
    ([], True, False), ({}, True, False), (None, True, False), ("unknown", True, False),
    ("responses", False, True), ("litellm", True, True), ("market", True, True), ("market", False, False),
])
def test_context_projection_rejects_unknown_gateway_shape(kind, verified, valid):
    check_projection(receipt(kind, verified), valid)


@pytest.mark.parametrize("attempt", [None, False, True, 0, -1, 1.0, "1", [], {}, 1, 2, 3])
@pytest.mark.parametrize("kind,verified", GATEWAYS)
def test_context_observation_requires_original_positive_attempt(attempt, kind, verified):
    check_projection(receipt(kind, verified, attempt), type(attempt) is int and attempt > 0)


@pytest.mark.parametrize("request_id,valid", [
    ("", False), (" ", False), ("\t\n", False), ("\u3000", False), ("\x1c", False),
    ("original", True), ("model_" + "a" * 32, True), ("legacy-请求", True),
])
@pytest.mark.parametrize("kind,verified", GATEWAYS)
def test_context_observation_requires_nonblank_original_request_id(request_id, valid, kind, verified):
    check_projection({**receipt(kind, verified), "_context_compact_at": 4000}, valid, request_id)


def test_large_receipt_is_exact_and_never_estimates_remaining_tokens():
    row = receipt("responses", False, count=2**1024, window=128 * 2**1024)
    result = request_context_capacity("original", row)
    assert result["recent_input_ratio"] == 0.007812 and result["current_remaining"] is None
    row["usage"]["total_tokens"] -= 1
    assert request_context_capacity("original", row)["status"] == "unknown"
