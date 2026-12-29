"""Select due verification checkpoints using the stored task schedule."""

from typing import Any

from sqlalchemy import JSON, BigInteger, Float, and_, case, cast, false, func, or_
from sqlalchemy.sql.elements import ColumnElement
from xcagi_core import REVERIFICATION_MAX_ATTEMPT, REVIEW_ATTEMPT_LIMIT

from app.application.agent_runtime.verification_budget import JOB_KEY, validate_runtime_time_totals
from app.domain.task_lifecycle.verification_schedule import malformed_goal_checkpoint


def readable_clock(runtime: dict[str, Any]) -> bool:
    try:
        validate_runtime_time_totals(runtime)
    except (TypeError, KeyError, ValueError, OverflowError):
        # Invalid intervals must not reach receipt refresh or the queue transaction.
        return False
    return True


def invalid_startup_checkpoint(metadata: Any, *keys: str) -> bool:
    if malformed_goal_checkpoint(metadata, *keys):
        return True
    return any(metadata.get(key) for key in keys) and not readable_clock(
        metadata.get("xiaox_runtime", {})
    )


class RecoveryFields:
    """Typed SQL projection of original run metadata, evaluated before LIMIT."""

    def __init__(self, column, dialect):
        self.payload: ColumnElement[Any]
        self.sqlite = dialect == "sqlite"
        if self.sqlite:
            self.payload = case((func.json_valid(column) == 1, column), else_="{}")
        elif dialect == "postgresql":
            self.payload = cast(
                case((func.pg_input_is_valid(column, "jsonb"), column), else_="{}"), JSON
            )
        else:
            raise ValueError("observation recovery requires SQLite or PostgreSQL")

    def value(self, *path):
        if self.sqlite:
            return func.json_extract(self.payload, "$.metadata." + ".".join(path))
        return func.json_extract_path_text(self.payload, "metadata", *path)

    def kind(self, *path):
        if self.sqlite:
            return func.json_type(self.payload, "$.metadata." + ".".join(path))
        return func.json_typeof(func.json_extract_path(self.payload, "metadata", *path))

    def flag(self, expected, *path):
        literal = "true" if expected else "false"
        if self.sqlite:
            return self.kind(*path) == literal
        return and_(self.kind(*path) == "boolean", self.value(*path) == literal)

    def due(self, key, counter, now):
        return and_(
            func.coalesce(self.kind(key), "null").in_(("object", "null")),
            self.number(key, counter, integer=True, missing=0).between(0, REVERIFICATION_MAX_ATTEMPT),
            self.number(key, "next_attempt_at", missing=0).between(0, now),
        )

    def number(self, key, name, *, integer=False, missing=None):
        kind, raw = self.kind(key, name), self.value(key, name)
        if self.sqlite:
            valid = (
                and_(kind == "integer", func.typeof(raw) == "integer")
                if integer
                else kind.in_(("integer", "real"))
            )
        else:
            valid = and_(
                kind == "number", func.pg_input_is_valid(raw, "bigint" if integer else "float8")
            )
            raw = cast(raw, BigInteger if integer else Float)
        # The planner may reorder WHERE terms. Guard the cast itself. Only a
        # missing member can default to zero, never an explicit null or bad type.
        return case((kind.is_(None), missing), (valid, raw))


def due_checkpoint(column: Any, dialect: str, now: float) -> ColumnElement[bool]:
    from app.application.agent_runtime.goal_admission import INVENTORY_KEY

    if dialect not in ("sqlite", "postgresql"):
        return false()
    fields = RecoveryFields(column, dialect)
    # A later review supersedes its frozen inventory even during backoff.
    return or_(
        and_(
            fields.value(JOB_KEY, "state").in_(("pending", "running", "needs_work")),
            fields.number(JOB_KEY, "attempts", integer=True).between(1, REVIEW_ATTEMPT_LIMIT),
            fields.number(JOB_KEY, "next_attempt_at").between(0, now),
        ),
        and_(
            fields.kind(JOB_KEY).is_(None),
            fields.value(INVENTORY_KEY, "state").in_(("running", "frozen")),
        ),
    )
