"""Policy for owner-enrolled notices about the original execution."""

from __future__ import annotations

from uuid import uuid4

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.results import execution_result_outcome_unknown


def registration_notice_grant(*, enabled, same_enrollment, previous, requested):
    """A new enrollment or a revoked preference cannot notify about an older slot."""
    if not enabled or requested is False:
        return None
    if same_enrollment and isinstance(previous, str) and previous:
        return previous
    return uuid4().hex if requested is True else None


def notice_receipt_key(
    *, queue, run, result_state, open_effects, recipient_scope, result_ready, verification_state
) -> str | None:
    """Only a settled failure or independently verified completion may notify."""
    expected = "completed" if result_ready else "failed"
    if (
        run.status != expected or result_state != expected
        or (result_ready and verification_state != "passed")
        or queue.state not in (("completed", "succeeded") if result_ready else ("failed",))
        or type(queue.execution_count) is not int or queue.execution_count <= 0
        or not queue.finished_at or queue.lease_owner or queue.lease_expires_at
        or open_effects
        or execution_result_outcome_unknown(run.final_output, include_execution=True)
    ):
        return None
    event = "employee_cron.result_ready" if result_ready else "employee_cron.execution_failed"
    return canonical_digest([
        event, queue.task_id, run.run_id, queue.execution_count, recipient_scope, run.user_id,
    ])
