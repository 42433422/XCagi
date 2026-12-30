"""Pinned app-server response fixtures; no actual account connection or usage."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from app.application.quota_window_projection import codex_subscription_windows

NOW = datetime(2026, 12, 30, tzinfo=UTC)
END = int((NOW + timedelta(hours=2)).timestamp())
OWNER = "synthetic-original-account"


def payload(owner=OWNER, used=25):
    window = {"usedPercent": used, "windowDurationMins": 300, "resetsAt": END}
    row = {"limitId": "codex", "primary": window, "secondary": {
        "usedPercent": 60, "windowDurationMins": 2000, "resetsAt": END,
    }}
    return {
        "accountId": owner, "ordinaryUsageAllowed": True, "rateLimits": row,
        "rateLimitsByLimitId": {"codex": row, "other": {"limitId": "other"}},
        "rateLimitUpsell": {"private": "must-not-disclose"},
    }


def read(value, owner=OWNER, checked=NOW.isoformat()):
    return codex_subscription_windows(value, expected_account_id=owner, checked_at=checked, now=NOW)


def test_exact_codex_account_windows_are_percent_not_tokens_and_not_fixed_periods():
    status, windows, admission = read(payload())
    assert status == "verified" and admission is True
    assert [window["remaining"] for window in windows] == [75, 40]
    assert [window["refresh_window"] for window in windows] == ["300 分钟（供应商记录）", "2000 分钟（供应商记录）"]
    assert all(window["unit"] == "%" for window in windows)
    assert "must-not-disclose" not in repr(windows) and OWNER not in repr(windows)
    assert read({**payload(), "ordinaryUsageAllowed": False})[2] is False
    assert read({**payload(), "ordinaryUsageAllowed": None})[2] is None
    assert read(payload(used=100))[1][0]["remaining"] == 0


def test_pre_multibucket_response_only_when_explicit_same_account():
    old = {**payload(), "rateLimitsByLimitId": None}
    assert read(old)[0] == "verified"
    del old["accountId"]
    assert read(old) == ("unknown", [], None)


@pytest.mark.parametrize("value", [None, {}, {"rateLimits": {"primary": {"usedPercent": 0}}}])
def test_missing_and_unbound_notification_never_pretend_to_be_balance(value):
    assert read(value) == ("unknown", [], None)


def test_wrong_owner_stale_and_non_codex_bucket_remain_unknown():
    assert read(payload(), owner="different-account") == ("unknown", [], None)
    assert read(payload(), owner=None) == ("unknown", [], None)
    assert read(payload(), checked=(NOW - timedelta(seconds=301)).isoformat()) == ("stale", [], None)
    assert read(payload(), checked=(NOW + timedelta(seconds=1)).isoformat()) == ("stale", [], None)
    assert read({**payload(), "rateLimitsByLimitId": {"other": payload()["rateLimits"]}}) == ("unknown", [], None)


@pytest.mark.parametrize("field,value", [
    ("usedPercent", -1), ("usedPercent", 101), ("usedPercent", True),
    ("usedPercent", 25.1), ("usedPercent", float("nan")),
    ("windowDurationMins", 0), ("windowDurationMins", None),
    ("resetsAt", None), ("resetsAt", 10**100),
])
def test_malformed_provider_windows_fail_closed(field, value):
    data = payload()
    data["rateLimits"]["primary"][field] = value
    assert read(data) == ("unknown", [], None)


def test_expired_window_does_not_show_old_balance():
    data = payload()
    data["rateLimits"]["primary"]["resetsAt"] = int(NOW.timestamp())
    assert read(data) == ("stale", [], None)


def test_parallel_observations_do_not_cross_accounts():
    pairs = [(payload(f"account-{i}", i % 100), f"account-{i}") for i in range(64)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda pair: read(pair[0], pair[1]), pairs))
        rejected = list(pool.map(lambda pair: read(pair[0], OWNER), pairs))
    assert [r[1][0]["remaining"] for r in results] == [100 - i for i in range(64)]
    assert all(r == ("unknown", [], None) for r in rejected)
