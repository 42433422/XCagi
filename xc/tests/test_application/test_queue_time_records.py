"""The original active lease observation must be finite and nonnegative."""

import json
import sqlite3
from http import HTTPStatus
from types import SimpleNamespace

import pytest

from app.domain.task_lifecycle.queue_time_records import (
    InvalidQueueTimeRecord,
    active_time_totals,
    interval_union,
    queue_activity,
    time_seconds,
)


def _persist(payload):
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE records (payload TEXT)")
        db.execute("INSERT INTO records VALUES (?)", (payload,))
        saved = db.execute("SELECT payload FROM records").fetchone()[0]
    assert saved == payload
    return saved


def _read_observation(value, *, finished=False):
    segment = {"lease_run_id": "run", "lease_owner": "worker", "execution_count": 1, "observed_at": value}
    if finished:
        segment["finished_at"] = 200.0
    payload = json.dumps({"execution": {"active_time": {"segments": [segment]}}})
    saved = _persist(payload)
    return SimpleNamespace(metadata=json.loads(saved)), saved


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), -1, True, "1", 10**400])
def test_invalid_active_observation_is_rejected_without_mutation(value):
    run, original = _read_observation(value)
    with pytest.raises(InvalidQueueTimeRecord):
        queue_activity(run)
    assert json.dumps(run.metadata) == original


@pytest.mark.parametrize("value", [0, 123, 123.25])
def test_valid_active_observation_is_preserved(value):
    run, original = _read_observation(value)
    assert queue_activity(run)["segments"][0]["observed_at"] == value
    assert json.dumps(run.metadata) == original


def test_finished_historical_observation_is_not_rewritten():
    run, original = _read_observation(float("nan"), finished=True)
    assert queue_activity(run)["segments"][0]["finished_at"] == 200.0
    assert json.dumps(run.metadata) == original


@pytest.mark.parametrize("value", [10**400, float("inf"), float("nan"), -1, True, "1", HTTPStatus.OK])
def test_invalid_budget_seconds_are_rejected(value):
    with pytest.raises(ValueError, match="original active time budget is invalid"):
        time_seconds(value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"initial_seconds": 10**400},
        {"measured": [[0, 10**400]]},
        {"unconfirmed": {"child": {"start": 0, "end": 10**400}}},
        {"initial_seconds": 1e308, "measured": [[0, 1e308]]},
        {"legacy_reserved_seconds": 1e308, "unconfirmed": {"child": {"start": 0, "end": 1e308}}},
    ],
)
def test_invalid_persisted_time_totals_are_rejected(overrides):
    state = {"initial_seconds": 0, "measured": [], "unconfirmed": {}, **overrides}
    payload = json.dumps(state, allow_nan=False)
    state = json.loads(_persist(payload))
    with pytest.raises(ValueError, match="original active time budget is invalid"):
        active_time_totals(state)
    assert json.dumps(state, allow_nan=False) == payload


def test_overlapping_time_totals_keep_original_accounting():
    state = {
        "initial_seconds": 3,
        "measured": [[1, 5], [3, 7]],
        "unconfirmed": {"child": {"start": 4, "end": 9}},
        "legacy_reserved_seconds": 2,
    }
    original = json.dumps(state)
    assert active_time_totals(state) == ([[1, 7]], 9, 4)
    assert json.dumps(state) == original


def test_time_union_retains_original_sum_precision_and_iterable_inputs():
    spans = [[0.2, 2.4], [2.7, 4.6], [4.8, 5.6]]
    expected = sum(stop - start for start, stop in spans)
    state = {"measured": spans[1:], "initial_seconds": 0, "unconfirmed": {}}
    assert active_time_totals(state, iter(spans[:1])) == (spans, expected, 0.0)
    pending = {str(i): {"start": a, "end": b} for i, (a, b) in enumerate(spans)}
    assert active_time_totals(dict(state, measured=[], unconfirmed=pending)) == ([], 0.0, expected)
    assert interval_union(map(iter, [(3, 4), (2, 3), (5, 5)])) == [[2, 4]]
    with pytest.raises(ValueError, match="active time interval ends before it starts"):
        interval_union([(1, 0)])


@pytest.mark.parametrize("now,reserved", [(4, 1), (5, 6)])
def test_live_and_expired_lease_tails_are_replaced_only_by_finished_evidence(now, reserved):
    from xcagi_core import fold_time_segments

    from app.application.agent_runtime.verification_budget import _time_state, _time_totals

    runtime = {"runtime_config": {"max_active_seconds": 30}}
    state = _time_state(runtime)
    row = {"started_at": 1, "observed_at": 2, "attempt": 1, "lease_run_id": "child",
           "lease_expires_at": 4, "deadline_at": 9}
    queue = {"active": True, "observed": 3, "expires": 5}
    args = runtime, state, now, [("child", [row])], lambda _: queue, _time_totals
    fold_time_segments(*args)
    assert (runtime["active_seconds"], runtime["active_reserved_seconds"]) == (2, reserved)
    row["finished_at"] = 4
    fold_time_segments(*args)
    assert runtime["active_seconds"] == 3 and not state["unconfirmed"] and not runtime["active_reserved_seconds"]
