"""One UI projection of already-authorized provider quota monitor observations.

No credentials, model call, provider fetching, or accounting belongs here.
"""
from datetime import datetime, timezone
from typing import Any


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value)
        return date if date.tzinfo is not None else None
    except ValueError:
        return None


def xiaomi_credit_windows(
    quota: dict[str, Any], *, checked_at: Any, now: datetime | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Consume the existing official MiMo monitor's normalized exact result."""
    sample = _date(checked_at)
    current = now or datetime.now(timezone.utc)
    if quota.get("source") != "xiaomi_token_plan_api" or quota.get("visibility") != "exact" or not sample:
        return "unknown", []
    if not 0 <= (current - sample).total_seconds() <= 300:
        return "stale", []
    rows = quota.get("resources")
    if not isinstance(rows, list):
        return "unknown", []
    for resource in rows:
        if not isinstance(resource, dict) or resource.get("resource") != "general":
            continue
        total, used, reset = (
            resource.get("total_credits"), resource.get("used_credits"), resource.get("interval_reset_at_ms"),
        )
        if type(total) is not int or total <= 0 or type(used) is not int or used < 0 or type(reset) is not int:
            continue
        try:
            end = datetime.fromtimestamp(reset / 1000, timezone.utc)
        except (OverflowError, OSError, ValueError):
            continue
        if end <= current:
            return "stale", []
        remaining = max(0, total - used)
        percent = remaining * 100 // total
        if type(quota.get("remaining_percent")) is not int or quota["remaining_percent"] != percent:
            return "unknown", []
        return "verified", [{
            "label": "MiMo 套餐计费周期",
            "unit": "Credit",
            "remaining": remaining,
            "used": used,
            "limit": total,
            "verified": True,
            "sampled_at": sample.isoformat(),
            "resets_at": end.isoformat(),
            "refresh_window": "供应商计费周期",
        }]
    return "unknown", []
