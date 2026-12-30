"""A read receipt cannot settle an interrupted parent run."""

from types import SimpleNamespace

import pytest

from app.domain.task_lifecycle.agent_runtime_results import failure_diagnostics
from tests.test_application.test_read_failure_classification import classify, read


@pytest.mark.parametrize(
    ("parent", "code"),
    [(state, "") for state in ("cancelled", "paused", "interrupted", "running")]
    + [("failed", "xiaox_runtime_failed"), ("failed", "runtime_event_conflict")],
)
def test_unsettled_read_preserves_parent_exit(parent, code):
    rows = [read("unknown")]
    result = classify(rows, expected="blocked", parent=parent, code=code)
    assert result["error_code"] == code
    assert result["retryable"] is False
    assert result["business_receipts"] == rows


@pytest.mark.parametrize(
    "conflict",
    [{"run_id": "other-run"}, {"task_id": "other-task"}, {"requires_reconciliation": True},
     {"result": {"reconciliation_required": True}}]
    + [{"execution": fact} for fact in (
        {"committed": True}, {"status": "running"}, {"pending_approval": True},
        {"outcome": "succeeded"}, {"ok": True},
    )],
)
def test_conflicting_read_does_not_offer_requery(conflict):
    row = read("unknown", owner=("child", "task"), **conflict)
    result = classify([row], expected="blocked")
    assert "重新查询" not in result["output"]


def test_matching_failed_read_can_still_offer_requery():
    proof = {"outcome": "not_executed", "committed": False}
    row = read("timed_out", owner=("child", "task"), execution=proof)
    result = classify([row], parent="completed")
    assert result["error_code"] == "business_read_failed"
    assert "重新查询" in result["output"]


@pytest.mark.parametrize(
    ("code", "stage"),
    [
        ("model_call_budget_exhausted", "model"),
        ("tool_call_budget_exhausted", "planning"),
        ("tool_loop_detected", "planning"),
    ],
)
def test_legacy_failure_diagnostics_retains_budget_and_loop_stage(code, stage):
    result = {"ok": False, "execution_state": "blocked", "error_code": code, "error": "stopped"}
    assert failure_diagnostics(SimpleNamespace(metadata={}), result) == {
        "failure_stage": stage,
        "failure_kind": code,
        "failure_reason": "stopped",
    }
