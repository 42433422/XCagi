"""Synthetic management quota fixtures; no customer ledger or provider calls."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.fastapi_routes.admin_control.usage_summary import UsageSummary, project_model_resources


@pytest.fixture(autouse=True)
def isolate_platform_account(monkeypatch):
    monkeypatch.setenv("XCAGI_CODEX_QUOTA_FILE", "")
    monkeypatch.delenv("XCAGI_PLATFORM_CODEX_ACCOUNT_ID", raising=False)


@pytest.fixture
def resource_api(monkeypatch):
    sample = {
        "available": True, "records": 2, "total_tokens": 25,
        "prompt_tokens": 15, "completion_tokens": 10,
        "cost_units": 99, "token": "synthetic-secret",
        "by_model": {
            "kimi/model": {"total": 20, "api_key": "synthetic-secret"},
            "mimo/model": {"total": 5},
        },
    }
    local = Mock(return_value=sample)
    legacy = Mock(return_value={"success": True})
    forbidden = Mock(side_effect=AssertionError("online or external collection is not allowed"))
    summary = UsageSummary(
        errors=SimpleNamespace(recoverable=lambda: (RuntimeError,)),
        to_int=int, collect_codex_usage=forbidden, collect_cursor_usage=forbidden,
        collect_local_ledger=local, collect_mimo_usage=forbidden, collect_trae_usage=forbidden,
        estimate_cost=forbidden, build_token_usage_summary=legacy,
    )
    app = FastAPI()
    app.add_api_route("/admin/model-resources", summary.admin_model_resources, methods=["GET"])
    app.add_api_route("/admin/token-usage", summary.admin_token_usage, methods=["GET"])
    monkeypatch.setattr("app.application.desktop_admin_gate.is_desktop_runtime", lambda: False)
    monkeypatch.setattr("app.application.desktop_admin_gate.assert_desktop_allows_session", lambda *_a, **_kw: None)
    monkeypatch.setattr("app.fastapi_routes.domains.misc.helpers._session_id_from_request", lambda _r: "fixture")
    monkeypatch.setattr("app.infrastructure.auth.dependencies.session_id_from_request", lambda _r: "fixture")
    monkeypatch.setattr("app.infrastructure.auth.dependencies.get_logged_in_user", lambda _r: SimpleNamespace(id=7))
    return TestClient(app), local, legacy, forbidden


@pytest.mark.parametrize("account_kind,market_is_admin,impersonating", [
    ("enterprise", False, None), ("personal", False, None),
    ("admin", False, None), ("admin", True, 123),
])
def test_management_resources_unavailable_to_other_identities(resource_api, monkeypatch, account_kind, market_is_admin, impersonating):
    client, local, legacy, forbidden = resource_api
    monkeypatch.setattr("app.application.session_account_meta.load_session_account_meta", lambda *_a, **_kw: {
        "account_kind": account_kind, "market_is_admin": market_is_admin,
        "local_user_id": 7, "impersonating_market_user_id": impersonating,
    })
    for path in ("/admin/model-resources", "/admin/model-resources?scope=customer_byok", "/admin/token-usage"):
        assert client.get(path).status_code == 403
    local.assert_not_called()
    legacy.assert_not_called()
    forbidden.assert_not_called()


def test_admin_refresh_is_read_only_and_minimized(resource_api, monkeypatch):
    client, local, legacy, forbidden = resource_api
    monkeypatch.setattr("app.application.session_account_meta.load_session_account_meta", lambda *_a, **_kw: {
        "account_kind": "admin", "market_is_admin": True, "local_user_id": 7,
    })
    first = client.get("/admin/model-resources")
    assert first.status_code == 200
    assert first.headers["Cache-Control"] == "no-store"
    body = first.json()
    assert body["scope"] == "platform_admin"
    assert body["ledger"]["total_tokens"] == 25
    assert [row["sample_tokens"] for row in body["providers"]] == [20, 5, None]
    for provider in body["providers"]:
        assert provider["quota_status"] == "unknown"
        assert provider["quota_windows"] == []
        assert provider["estimated_work_seconds"] is None
    assert body["task_budget"]["remaining_cost_units"] is None
    assert "synthetic-secret" not in first.text
    assert '"cost_units":99' not in first.text
    local.return_value = {"available": False, "reason": "synthetic-secret"}
    second = client.get("/admin/model-resources")
    assert second.json()["ledger"]["total_tokens"] is None
    assert second.json()["providers"][0]["sample_tokens"] is None
    assert datetime.fromisoformat(second.json()["sampled_at"]) >= datetime.fromisoformat(body["sampled_at"])
    assert local.call_count == 2
    forbidden.assert_not_called()
    legacy.assert_not_called()
    assert client.get("/admin/token-usage").status_code == 200
    legacy.assert_called_once()


def test_missing_session_rejected_before_collector(resource_api, monkeypatch):
    client, local, legacy, forbidden = resource_api
    def unauthorized(_request):
        raise HTTPException(status_code=401, detail="fixture")
    monkeypatch.setattr("app.infrastructure.auth.dependencies.get_logged_in_user", unauthorized)
    assert client.get("/admin/model-resources").status_code == 401
    local.assert_not_called()
    legacy.assert_not_called()
    forbidden.assert_not_called()


def test_untrusted_estimates_never_become_available_provider_quotas():
    result = project_model_resources({
        "available": True, "estimated": True, "total_tokens": 1, "credits_quota": 999,
        "by_model": {"mimo/m": {"total": 1}},
    })
    assert result["ledger"]["total_tokens"] is None
    assert all(row["quota_windows"] == [] and row["sample_tokens"] is None for row in result["providers"])



def test_desktop_console_whitelists_only_exact_read():
    from app.application.desktop_admin_gate import console_read

    path = "/api/xcmax/admin/model-resources"
    request = SimpleNamespace(method="GET", url=SimpleNamespace(path=path))
    assert console_read(request)
    request.method = "POST"
    assert not console_read(request)
    request.method = "GET"
    request.url.path = path + "/other"
    assert not console_read(request)


def test_existing_mimo_quota_projection_uses_only_exact_current_window():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(UTC)
    sample = now.isoformat()
    future = int((now + timedelta(hours=1)).timestamp() * 1000)
    row = {
        "provider": "xiaomi", "configured": True,
        "visibility": "exact", "source": "xiaomi_token_plan_api", "remaining_percent": 75,
        "resources": [{"resource": "general", "total_credits": 100, "used_credits": 25,
                       "interval_reset_at_ms": future}],
    }
    snapshot = {"ok": True, "scope": "platform_ai_employees", "live_probe": False,
                "checked_at": sample, "providers": [row]}
    result = project_model_resources({}, snapshot)
    assert result["providers"][1]["quota_status"] == "verified"
    assert result["providers"][1]["quota_windows"][0]["remaining"] == 75
    assert result["providers"][0]["quota_windows"] == []
    for change in (
        {**snapshot, "live_probe": True},
        {**snapshot, "scope": "customer_byok"},
        {**snapshot, "checked_at": (now - timedelta(minutes=6)).isoformat()},
        {**snapshot, "providers": [{**row, "visibility": "inferred"}]},
    ):
        assert project_model_resources({}, change)["providers"][1]["quota_windows"] == []
    row.update(remaining_percent=0, resources=[{"resource": "general", "total_credits": 100,
        "used_credits": 105, "interval_reset_at_ms": future}])
    assert project_model_resources({}, snapshot)["providers"][1]["quota_windows"][0]["remaining"] == 0


def test_bound_codex_snapshot(tmp_path, monkeypatch):
    import json

    path = tmp_path / "quota.json"
    monkeypatch.setenv("XCAGI_CODEX_QUOTA_FILE", str(path))
    monkeypatch.setenv("XCAGI_PLATFORM_CODEX_ACCOUNT_ID", "owner")
    now = datetime.now(UTC)
    data = {"accountId": "owner", "checked_at": now.isoformat(), "rateLimits": {
        "limitId": "codex", "primary": {"usedPercent": 93, "windowDurationMins": 10080,
                                       "resetsAt": int(now.timestamp()) + 600}}}

    def read():
        return next(p for p in project_model_resources({})["providers"] if p["provider"] == "Codex")

    assert read()["quota_status"] == "unknown"
    path.write_text(json.dumps(data))
    assert read()["quota_windows"][0]["remaining"] == 7
    assert "owner" not in str(read())
    monkeypatch.setenv("XCAGI_PLATFORM_CODEX_ACCOUNT_ID", "other")
    assert read()["quota_windows"] == []


def test_kimi_subscription_is_not_moonshot_cash():
    row = {"provider":"kimi_code","configured":True,"source":"kimi_code_usages","visibility":"exact",
           "resources":[{"resource":name,"used_ratio":0.0759,"reset_time":"2099-01-01T00:00:00Z"}
                        for name in ("limit_5h","limit_month_total","limit_month_code")]}
    snap = {"scope":"platform_ai_employees","ok":True,"checked_at":datetime.now(UTC).isoformat(),
            "live_probe":False,"providers":[row]}
    def windows():
        return project_model_resources({},snap)["providers"][0]["quota_windows"]
    assert [w["remaining"] for w in windows()] == [92.41]*3
    row["source"]="moonshot_cn_open_api_prepaid_balance"
    assert not windows()
    row["source"]="kimi_code_usages"
    snap["checked_at"]="2020-01-01T00:00:00Z"
    assert not windows()
