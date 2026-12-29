"""Select due SQL runs for verification recovery using the same eligibility in both engines."""

from __future__ import annotations

from xcagi_core import REVERIFICATION_DONE, REVERIFICATION_STATES
from xcagi_core import reverification_eligible as _eligible

from app.application.agent_orchestrator.queue_claim_filters import observation_unleased
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

VERIFICATION_RECOVERY_KEY = "verification_recovery"
_KEY = VERIFICATION_RECOVERY_KEY


def _candidates(repository, now: float, limit: int):
    """Filter due original rows before LIMIT, including recovery after startup."""
    from sqlalchemy import and_, func, or_

    from app.application.agent_orchestrator.result_verification import PROTOCOL
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.verification_schedule import RecoveryFields
    from app.db.models.agent import AgentRunRecord as Run
    from app.db.models.agent import AgentTaskExecutionRecord as Execution

    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        # Automatic recovery requires the durable, paired run/queue transaction.
        return []
    repository._ensure_schema()
    SQLAlchemyTaskExecutionRepository(session_factory=repository._session_factory)._ensure_schema()
    with repository._session_scope(read_only=True) as db:
        dialect = db.get_bind().dialect.name
        if dialect not in ("sqlite", "postgresql"):
            return []
        fields = RecoveryFields(Run.payload_json, dialect)
        status = fields.value(_KEY, "status")
        reason = fields.value(_KEY, "reason_code")
        ack = (_KEY, "para_ack_checked")
        rows = (
            db.query(Run)
            .join(Execution, Execution.run_id == Run.run_id)
            .filter(
                Run.status.in_(REVERIFICATION_STATES),
                Execution.state.in_(("blocked", "failed", "unknown")),
                Execution.user_id == Run.user_id,
                Execution.tenant_id
                == func.coalesce(fields.value("runtime_context", "tenant_id"), ""),
                Execution.task_id
                == func.coalesce(
                    func.nullif(fields.value("task_context", "task_id"), ""), Run.run_id
                ),
                observation_unleased(),
                (Execution.state == "failed") == (func.coalesce(Execution.finished_at, "") != ""),
                fields.value("verification", "protocol") == PROTOCOL,
                # Reject malformed observation state before LIMIT, not after it.
                fields.due(_KEY, "attempt", now),
                func.coalesce(fields.kind(_KEY, "status"), "null").in_(
                    ("text" if fields.sqlite else "string", "null")
                ),
                or_(
                    func.coalesce(status, "").notin_(REVERIFICATION_DONE),
                    and_(status == "observed", reason == "verification_finalization_blocked"),
                    and_(
                        status == "not_recoverable",
                        reason == "verification_receipt_not_observable",
                        or_(fields.value(*ack).is_(None), fields.flag(False, *ack)),
                        fields.value("runtime_context", "source") == "super_employee",
                    ),
                ),
                fields.number(_KEY, "lease_until", missing=0).between(0, now),
            )
            .order_by(Run.updated_at.asc(), Run.run_id.asc())
            .limit(limit)
        )
        return [
            run
            for row in rows
            if (run := repository._record_to_run(row)) is not None and _eligible(run, now)
        ]
