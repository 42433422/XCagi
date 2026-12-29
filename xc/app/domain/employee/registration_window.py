"""UTC window and weekday constraints on the original owner-scoped employee registration."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


class InvalidRegistrationWindow(ValueError):
    """An explicit or preserved registration bound cannot be interpreted safely."""


def _instant(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 48 or "T" not in value:
        raise InvalidRegistrationWindow("有效期必须使用含时区的 ISO 8601 日期时间")
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is not None and result.utcoffset() is not None:
            return result.astimezone(UTC)
    except (ValueError, OverflowError) as error:
        raise InvalidRegistrationWindow("无法解析有效期") from error
    raise InvalidRegistrationWindow("有效期缺少时区")


def window_fields(old: dict, update: dict | None) -> dict:
    values = {key: _instant((update or {}).get(key, old.get(key))) for key in ("effective_start", "effective_end")}
    start, end = values.values()
    if start is not None and end is not None and start >= end:
        raise InvalidRegistrationWindow("有效期结束时间须晚于开始时间")
    return {key: value.isoformat() if value is not None else None for key, value in values.items()}


def window_state(record: dict, when: datetime) -> str:
    try:
        start, end = _instant(record.get("effective_start")), _instant(record.get("effective_end"))
        if start is not None and end is not None and start >= end:
            return "invalid"
        if start and when < start:
            return "upcoming"
        if end and when >= end:
            return "expired"
        return "active"
    except (ValueError, TypeError, OverflowError):
        return "invalid"


def registered_schedule_matches(record: dict[str, Any], job: Any, *, prefix: str = "") -> bool:
    """Match the same frozen fields on enrollments and original cron runs."""
    for name, expected in job.calendar_fields().items():
        key = prefix + name
        if key not in record and name == "schedule_rule" and job.monthdays:
            continue  # Legacy monthly grants were bound by monthly_rule alone.
        value = record.get(key, list(range(1, 8)) if name == "weekdays" else None)
        if isinstance(expected, list) and (
            not isinstance(value, list) or any(type(day) is not int for day in value)
        ):
            return False
        if value != expected:
            return False
    return bool(job.monthdays) or not any(prefix + k in record for k in ("monthdays", "monthly_rule"))
