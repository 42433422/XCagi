"""Read-only admission predicate for original Xiaox receipt projection."""

from __future__ import annotations

from typing import Any

from xcagi_core import receipt_continuation, receipt_projection_allowed, stale_desktop_read

from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    receipt_verified,
    verified_receipt_artifacts,
)
from app.domain.task_lifecycle.results import StepOutputs, execution_result_proven_not_executed
from app.domain.task_lifecycle.verification_schedule import readable_review_source


def projection_allowed(run: AgentRun) -> bool:
    return receipt_projection_allowed(run, readable_review_source)


def _continuation_ready(run: AgentRun, rows: list[dict[str, Any]]) -> bool:
    return receipt_continuation(run, rows, receipt_verified, StepOutputs, execution_result_proven_not_executed)


def verified_draft_review_ready(
    run: AgentRun, rows: list[dict[str, Any]], result: dict[str, Any], status: str
) -> bool:
    metadata = run.metadata["xiaox_runtime"]
    # The native turn ends at approval. Only its verified draft can now await review.
    source_key = run.metadata.get("runtime_current_request_key")
    request = (run.metadata.get("runtime_requests") or {}).get(source_key) or {}
    original = request.get("result") or {}
    return bool(
        status == "failed"
        and metadata.get("runtime_status") == "failed"
        and source_key
        and request.get("state") == "returned"
        and original.get("pending_approval") is True
        and original.get("execution_state") == "waiting_user"
        and original.get("run_id") == run.run_id
        and all(receipt_verified(row) for row in rows)
        and not result.get("reconciliation_required")
        and verified_receipt_artifacts(
            [row for row in rows if (row.get("draft_scope") or {}).get("request_key") == source_key],
            drafts=True,
        )
    )


def reusable_read(run: AgentRun, spec, params: dict, args: dict, call_id: str) -> tuple[str, dict] | None:
    """Return the existing call and its projection hints, never dispatch it again."""
    # A query cannot replace a plan dependency or a fresh page snapshot.
    if "goal_node_id" in args or run.metadata.get("runtime_hierarchy"):
        return None
    action = (spec.tool_id, spec.action)
    if action == ("browser", "observe") or (spec.tool_id.startswith("mcp__") and spec.action == "browser_snapshot"):
        return None
    runtime = run.metadata["xiaox_runtime"]
    calls = runtime.get("calls", {})
    fingerprint = canonical_digest({"tool_id": spec.tool_id, "action": spec.action, "params": params})
    generation = runtime.get("generation")
    retry_available = True
    progressed = False
    for existing_id, existing in reversed(calls.items()):
        if existing.get("generation") != generation or existing.get("read_only") is not True:
            break
        receipt = existing.get("receipt") or {}
        # An invalidated snapshot also invalidates earlier frames. SQL still owns call_id replay.
        if action == ("desktop_automation", "computer_observe") and stale_desktop_read(receipt):
            break
        if existing.get("fingerprint") != fingerprint:
            progressed |= existing.get("state") == "completed" and receipt.get("verified") is True
            continue
        if existing.get("goal_node_id") or (call_id != existing_id and call_id in calls):
            break
        if existing.get("state") in {"blocked", "failed"} and not progressed:
            # Only one explicitly retryable failure admits another identical read.
            records = receipt.get("tool_calls") or []
            output = records[-1].get("output") if records else None
            if not isinstance(output, dict) or output.get("success") is not False:
                break
            if retry_available and output.get("retryable") is True and not receipt.get("reconciliation_required"):
                retry_available = False
                continue
            return existing_id, {
                "retryable": False,
                "next_step": "原参数未取得新证据，已保留失败回执。请修正参数或换其他已授权途径。",
            }
        if existing.get("state") == "completed" and receipt.get("success") is True:
            return existing_id, {"message": "相同查询本轮已完成，直接使用原结果，不要重复查询。"}
        break
    return None
