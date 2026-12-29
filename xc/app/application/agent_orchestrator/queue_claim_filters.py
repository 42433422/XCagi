"""Shared SQL predicates for queue scans and the final claim update."""

from typing import Any

from sqlalchemy import and_, func
from sqlalchemy.orm import Session


def queue_snapshot(db: Session, row: Any) -> Any:
    """A queue replacement must match the complete original identity and lease."""
    from app.db.models.agent import AgentTaskExecutionRecord

    return db.query(AgentTaskExecutionRecord).filter_by(
        run_id=row.run_id, task_id=row.task_id, user_id=row.user_id, tenant_id=row.tenant_id,
        state=row.state, execution_count=row.execution_count, updated_at=row.updated_at,
        lease_owner=row.lease_owner, lease_expires_at=row.lease_expires_at,
    )


def lock_queue_snapshot(db: Session, run_id: str, row: Any) -> bool:
    """Fence the original observation even on SQLite, which ignores FOR UPDATE."""
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    if row.run_id != run_id:
        return False
    matched: int = queue_snapshot(db, row).update(
        {Row.updated_at: Row.updated_at}, synchronize_session=False
    )
    return matched == 1


def claimable_fields(db: Session) -> Any:
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    # PostgreSQL INTEGER must have room for the next claim. SQLite can also
    # contain text or fractional values despite an INTEGER column declaration.
    checks = [
        func.coalesce(Row.finished_at, "") == "",
        Row.execution_count.between(0, 2**31 - 2),
        Row.recovery_count.between(0, 2**31 - 2),
    ]
    if db.get_bind().dialect.name == "sqlite":
        checks.extend(
            func.typeof(column) == "integer"
            for column in (Row.priority, Row.execution_count, Row.recovery_count)
        )
    return and_(*checks)


def observation_unleased() -> Any:
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    return and_(
        func.coalesce(Row.lease_owner, "") == "",
        func.coalesce(Row.lease_expires_at, "") == "",
    )


def _without_lease() -> Any:
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    return and_(observation_unleased(), func.coalesce(Row.heartbeat_at, "") == "")


def unleased_queue_row() -> Any:
    from app.db.models.agent import AgentTaskExecutionRecord as Row

    return and_(Row.state == "queued", _without_lease())


def intact_approval(db: Session) -> Any:
    """A decision must not clear an old lease or publish an unclaimable task."""
    from app.db.models.agent import AgentTaskExecutionRecord as Row
    from app.domain.task_lifecycle.adapters import APPROVAL_STATES

    return and_(Row.state.in_(tuple(APPROVAL_STATES)), claimable_fields(db), _without_lease())
