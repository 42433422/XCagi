"""Pure holdout scoring shared by recovery advice and the existing learner.

The caller supplies independently checked original SQL observations. These
scores grant no tool authority and never update the contextual-bandit weights.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from xcagi_core import recovery_metrics


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def evaluate_recovery_strategy(
    observations: list[dict[str, Any]],
    *,
    training_family: str,
    training_finished_at: str,
) -> dict[str, Any]:
    """Count independent later task families, never children of the training task."""
    return recovery_metrics(observations, training_family, training_finished_at, _time)
