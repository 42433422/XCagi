"""Check the visible result against the original recovery state and retained receipts."""

import copy

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import preserve_run_evidence


def test_late_snapshot_cannot_replace_or_alias_committed_stream_receipts():
    original = AgentRun("owner", "read", status="running")
    original.metadata["stream_tool_audit"] = [{"sequence": 2, "record": {"rows": []}}]
    incoming = copy.deepcopy(original)
    incoming.metadata["stream_tool_audit"] = [{"sequence": 1, "record": {}}]
    preserve_run_evidence(incoming, original)
    rows = incoming.metadata["stream_tool_audit"]
    assert [r["sequence"] for r in rows] == [1, 2]
    rows[1]["record"]["rows"].append("changed")
    assert not original.metadata["stream_tool_audit"][0]["record"]["rows"]
    with pytest.raises(ValueError, match="sequence already has different evidence"):
        preserve_run_evidence(incoming, original)


@pytest.mark.parametrize("status", ["cancelled", "failed", "blocked", "paused"])
def test_unknown_control_summary_keeps_reconciliation_visible(status):
    from app.application.agent_orchestrator.business_harness import _result_summary

    run = AgentRun(user_id="owner", message="unknown business outcome", status=status)
    run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    assert "已有调用的结果待核对" in _result_summary(run, [{"message": "已完成"}])
