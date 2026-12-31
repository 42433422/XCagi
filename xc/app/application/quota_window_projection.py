"""One UI projection of already-authorized provider quota monitor observations.

No credentials, model call, provider fetching, or accounting belongs here.
"""
from datetime import UTC, datetime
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
    current = now or datetime.now(UTC)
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
            end = datetime.fromtimestamp(reset / 1000, UTC)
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


def codex_subscription_windows(
    response: dict[str, Any] | None, *, expected_account_id: str | None,
    checked_at: Any, now: datetime | None = None,
) -> tuple[str, list[dict[str, Any]], bool | None]:
    """Normalize only a full bound-account read (Codex app-server v0.171.0).

    The caller must own an independently authorized account connection and provide
    its expected account ID, never one taken from the response itself. Rolling
    notifications omit account identity and must trigger an authorized reread.
    Percentages describe quota consumption, not admission, money or token counts.
    """
    if not isinstance(response, dict) or not isinstance(expected_account_id, str) or not expected_account_id:
        return "unknown", [], None
    if response.get("accountId") != expected_account_id:
        return "unknown", [], None
    sample = _date(checked_at)
    current = now or datetime.now(UTC)
    if sample is None:
        return "unknown", [], None
    if not 0 <= (current - sample).total_seconds() <= 300:
        return "stale", [], None
    # Prefer the exact codex bucket. Do not substitute other model balances.
    buckets = response.get("rateLimitsByLimitId")
    row = buckets.get("codex") if isinstance(buckets, dict) else response.get("rateLimits") if buckets is None else None
    if not isinstance(row, dict) or row.get("limitId") not in ("codex", None):
        return "unknown", [], None
    admission = response.get("ordinaryUsageAllowed")
    admission = admission if type(admission) is bool else None
    windows = []
    for key, label in (("primary", "主额度窗口"), ("secondary", "第二额度窗口")):
        window = row.get(key)
        if window is None:
            continue
        if not isinstance(window, dict):
            return "unknown", [], None
        used, minutes, reset = (
            window.get("usedPercent"), window.get("windowDurationMins"), window.get("resetsAt"),
        )
        if type(used) is not int or not 0 <= used <= 100 or type(minutes) is not int or minutes <= 0:
            return "unknown", [], None
        if type(reset) is not int:
            return "unknown", [], None
        try:
            end = datetime.fromtimestamp(reset, UTC)
        except (ValueError, OverflowError, OSError):
            return "unknown", [], None
        if end <= current:
            return "stale", [], None
        windows.append({
            "label": f"Codex {label}", "unit": "%", "remaining": 100 - used,
            "used": used, "limit": 100, "verified": True,
            "sampled_at": sample.isoformat(), "resets_at": end.isoformat(),
            "refresh_window": f"{minutes} 分钟（供应商记录）",
        })
    return ("verified", windows, admission) if windows else ("unknown", [], None)

def kimi_code_windows(quota: dict[str, Any], *, checked_at: Any) -> tuple[str, list[dict[str, Any]]]:
    sample = _date(quota.get("checked_at", checked_at))
    if quota.get("source") != "kimi_code_usages" or quota.get("visibility") != "exact" or not sample:
        return "unknown", []
    now = datetime.now(UTC)
    if not 0 <= (now - sample).total_seconds() <= 300:
        return "stale", []
    labels = {"limit_5h":"5 小时", "limit_7d":"7 天", "limit_month_total":"月总量", "limit_month_code":"月代码"}
    windows = []
    rows = quota.get("resources")
    for row in rows if isinstance(rows,list) else []:
        if not isinstance(row,dict):
            continue
        label = labels.get(str(row.get("resource")))
        ratio, end = row.get("used_ratio"), _date(row.get("reset_time"))
        if not label or type(ratio) not in (float,int) or not 0 <= ratio <= 1 or not end or end <= now:
            continue
        used = round(ratio * 100, 6)
        windows.append({"label": f"Kimi Code · {label}", "unit":"%", "used":used, "limit":100,
                        "remaining":round(100-used,6), "verified":True, "refresh_window":label,
                        "sampled_at":sample.isoformat(), "resets_at":end.isoformat()})
    return ("verified", windows) if windows else ("unknown", [])
