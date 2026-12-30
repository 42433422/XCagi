from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_binding import (
    _assert_quarantined,
    _binding_with_observed_time,
    _reject_time_edit,
)


@pytest.mark.parametrize("save_kind", ["save", "save_if_unchanged"])
@pytest.mark.parametrize("archive", ["move", "mixed", "foreign", "empty", "null", "marker"])
def test_historical_time_and_calls_remain_quarantined_across_sql_saves(
    trusted_actor, save_kind, archive
):
    from app.application.agent_runtime.verification_budget import time_budget_write

    store, run, grant = _binding_with_observed_time(trusted_actor())
    store.claim_call(
        run.run_id,
        "original",
        tool_id="customers",
        action="list",
        params={},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    original = store.repository.get(run.run_id)

    def persist(candidate, expected):
        if save_kind == "save":
            store.repository.save(candidate)
        else:
            assert store.repository.save_if_unchanged(candidate, expected)

    # Namespace changes cannot discard the original call even before quarantine.
    damaged = copy.deepcopy(original)
    damaged.metadata["codex_runtime"] = damaged.metadata.pop("xiaox_runtime")
    damaged.metadata["codex_runtime"]["calls"].clear()
    _reject_time_edit(store.repository, original, damaged, save_kind)

    saved = copy.deepcopy(original)
    if archive == "marker":
        saved.intent = "codex.runtime"
        saved.metadata.update(runtime_type="codex", _codex_history=[])
        saved.final_output["codex_result"] = {"original": "receipt"}
    else:
        saved.metadata["codex_runtime"] = copy.deepcopy(saved.metadata["xiaox_runtime"])
        if archive == "move":
            saved.metadata.pop("xiaox_runtime")
        elif archive == "foreign":
            saved.metadata["codex_runtime"] = {"calls": {"old": {"state": "unknown"}}}
        elif archive == "empty":
            saved.metadata["codex_runtime"] = {}
        elif archive == "null":
            saved.metadata["codex_runtime"] = None
    persist(saved, original)
    saved = store.repository.get(run.run_id)
    ledger_key = "xiaox_runtime" if "xiaox_runtime" in saved.metadata else "codex_runtime"
    assert saved.metadata[ledger_key] == original.metadata["xiaox_runtime"]
    assert saved.metadata[ledger_key]["active_seconds"] == 7.0

    # Unrelated metadata may advance without altering either original ledger.
    saved.metadata["archive_note"] = "awaiting reconciliation"
    persist(saved, store.repository.get(run.run_id))
    before = store.repository.get(run.run_id)
    for damage in ("erase", "usage", "calls", "child", "alias", "activate"):
        changed = copy.deepcopy(before)
        if damage == "erase":
            changed.metadata.pop(ledger_key)
        elif damage == "usage":
            changed.metadata[ledger_key]["active_seconds"] = 0.0
        elif damage == "calls":
            changed.metadata[ledger_key]["calls"].clear()
        elif damage == "child":
            changed.metadata[ledger_key]["calls"]["original"]["child_task_id"] = "another-task"
        elif damage == "alias":
            changed.metadata["codex_runtime"] = {"replacement": True}
        else:
            changed.metadata.pop("codex_runtime", None)
            changed.metadata.pop("_codex_history", None)
            changed.final_output.pop("codex_result", None)
            changed.intent = "xiaox.runtime"
            changed.metadata["runtime_type"] = "xiaox"
            changed.metadata["xiaox_runtime"] = copy.deepcopy(original.metadata["xiaox_runtime"])
        _reject_time_edit(store.repository, before, changed, save_kind)
    # A host time transaction also cannot authorize a protocol migration.
    with time_budget_write(run.run_id):
        _reject_time_edit(store.repository, before, changed, save_kind)
    _assert_quarantined(store, before, grant.mcp_token)


@pytest.fixture
def checked_read():
    from tests.fixtures.xiaox_runtime import receipt

    row = receipt(verified=False, child_run_id="r1", child_task_id="t1")
    row["receipt"].pop("tool_calls")
    row["receipt"]["verification"]["protocol"] = "xcagi.result-verification.v1"
    return row


@pytest.mark.parametrize("peer_state", ["failed", "cancelled", "rejected"])
def test_contract_checked_read_stays_continuation_ready_after_peer_failure(peer_state, checked_read):
    from app.domain.task_lifecycle.agent_runtime_results import read_failure_message
    from app.infrastructure.xiaox.receipt_projection import _continuation_ready
    from tests.test_application.test_read_failure_classification import read

    proof = {k: checked_read["receipt"][k] for k in ("status", "success", "verified", "verification")}
    read_row = read("completed", **proof)
    read_row.update(call_id="status", tool_id="desktop_automation", action="computer_status")
    failed_row = read(peer_state, message="需要屏幕录制权限")
    failed_row.update(call_id="observe", tool_id="desktop_automation", action="computer_observe")
    prior = [
        {**row, "state": "running", "receipt": {**row["receipt"], "status": "running"}}
        for row in (read_row, failed_row)
    ]
    run = AgentRun(user_id="u", message="看看现在本机前台是什么窗口", status="running", intent="xiaox.runtime")
    run.final_output["xiaox_result"] = {"exit_status": "running", "business_receipts": prior}
    assert _continuation_ready(run, [read_row, failed_row]) is True
    assert not _continuation_ready(run, [read_row, {**failed_row, "read_only": False}])
    uncertain = {**read_row["receipt"], "execution": {"outcome": "unknown"}}
    assert not _continuation_ready(run, [{**read_row, "receipt": uncertain}, failed_row])
    prior[:] = [{**read_row, "state": "unknown"}, {**failed_row, "call_id": "other"}]
    assert not _continuation_ready(run, [read_row, failed_row])
    run.final_output["xiaox_result"]["exit_status"] = "continuation_pending"
    assert _continuation_ready(run, [read_row, failed_row])
    assert not _continuation_ready(run, [])
    assert not _continuation_ready(run, [{**read_row, "receipt": uncertain}, failed_row])
    if peer_state == "cancelled":
        assert read_failure_message([read_row, failed_row]) == "操作已取消，未执行。"


def test_contract_checked_read_counts_as_complete_except_desktop_observation(checked_read):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.agent_runtime_results import receipt_read_complete

    def row(tool_id, action, *, read_only=True):
        operation = {"tool_id": tool_id, "action": action, "params": {"limit": 1}}
        return {
            **checked_read,
            **operation,
            "call_id": "c1",
            "read_only": read_only,
            "fingerprint": canonical_digest(operation),
        }

    catalog = row("enterprise_cognition", "catalog")
    assert receipt_read_complete(catalog)
    for changed in ({"limit": 2}, {"limit": float("nan")}, {"limit": object()}):
        assert not receipt_read_complete({**catalog, "params": changed})
    assert not receipt_read_complete({**catalog, "child_run_id": "another"})
    assert not receipt_read_complete(row("desktop_automation", "computer_status"))
    assert not receipt_read_complete(row("customers", "create", read_only=False))
