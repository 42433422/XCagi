"""Read-only admission predicate for original Xiaox receipt projection."""

from __future__ import annotations

from typing import Any

from xcagi_core import receipt_continuation, receipt_projection_allowed

from app.application.agent_orchestrator.run_models import AgentRun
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
