"""UTC window and weekday constraints on the original owner-scoped employee registration."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

from xcagi_core import employee_calendar_matches, employee_registration_window

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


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


def _tick(value: datetime | None) -> int | None:
    return None if value is None else (value - _EPOCH) // _MICROSECOND


@lru_cache(maxsize=128)
def _bound(value: str | None) -> int | None:
    # Only immutable ISO instants, never owners, consent decisions or current time.
    return _tick(_instant(value))


def window_fields(old: dict, update: dict | None) -> dict:
    values = {key: _instant((update or {}).get(key, old.get(key))) for key in ("effective_start", "effective_end")}
    start, end = values.values()
    if employee_registration_window(_tick(start), _tick(end), None, None) == "invalid":
        raise InvalidRegistrationWindow("有效期结束时间须晚于开始时间")
    return {key: value.isoformat() if value is not None else None for key, value in values.items()}


def window_state(record: dict, when: datetime, *, now: datetime | None = None) -> str:
    try:
        start, end = _bound(record.get("effective_start")), _bound(record.get("effective_end"))
        if start is None and end is None:
            return "active"
        if when is None:
            return "invalid"
        return employee_registration_window(start, end, _tick(when), _tick(now))
    except (ValueError, TypeError, OverflowError):
        return "invalid"


def registered_schedule_matches(record: dict[str, Any], job: Any, *, prefix: str = "") -> bool:
    return employee_calendar_matches(record, job.calendar_fields(), prefix)


def enrollment_matches(record: dict[str, Any], job: Any) -> bool:
    return record.get("enabled") is True and registered_schedule_matches(record, job)
