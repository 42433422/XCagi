"""Public task budget interface. The native ledger owns all cost arithmetic."""

from __future__ import annotations

from typing import Any

from xcagi_core import AI_COST_BUDGET_KEYS as AI_COST_BUDGET_KEYS
from xcagi_core import assess_budget, commit_budget
from xcagi_core import extract_ai_cost_budget_units as extract_ai_cost_budget_units
from xcagi_core import parse_cost_units as parse_cost_units


def refresh_ai_budget_metadata(run: Any) -> None:
    apply_ai_budget_metadata(run)


def apply_ai_budget_metadata(run: Any, *sources: dict[str, Any] | None) -> None:
    """Resume may tighten a budget, never replenish it."""
    if isinstance(metadata := getattr(run, "metadata", None), dict):
        commit_budget(metadata, sources)


def budget_exceeded_payload(
    run: Any, *, additional_cost_units: int = 0, scope: str = ""
) -> dict[str, Any] | None:
    if isinstance(metadata := getattr(run, "metadata", None), dict):
        return assess_budget(metadata, additional_cost_units, scope)
    return None
