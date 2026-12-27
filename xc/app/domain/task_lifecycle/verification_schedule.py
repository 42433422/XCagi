"""Validation of original goal review records, shared with startup and receipt projection."""

from typing import Any

from xcagi_core import (  # noqa: F401
    malformed_goal_checkpoint,
    readable_review_budget,
    readable_review_inputs,
    readable_review_receipts,
    readable_review_source,
    review_progress,
    valid_recovery_time,
    valid_schedule,
)


def readable_review_progress(job: Any) -> bool:
    return review_progress(job) is not None
