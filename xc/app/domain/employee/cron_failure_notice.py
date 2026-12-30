"""Policy for owner-enrolled notices about the original execution."""

from __future__ import annotations

from xcagi_core import employee_notice_event

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.results import execution_result_outcome_unknown


def notice_receipt_key(
    *, queue, run, result_state, open_effects, recipient_scope, result_ready, verification_state
) -> str | None:
    """Only a settled failure or independently verified completion may notify."""
    event = employee_notice_event(
        queue, run.status, result_state, result_ready, verification_state, open_effects
    )
    if event is None or execution_result_outcome_unknown(run.final_output, include_execution=True):
        return None
    return canonical_digest([
        event, queue.task_id, run.run_id, queue.execution_count, recipient_scope, run.user_id,
    ])
