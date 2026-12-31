"""A security duty receipt is not a deployment approval."""
from copy import deepcopy

import pytest

from app.application import market_account
from app.application.employee_runtime import management_skills, security_clearance
from app.utils.async_runtime import run_coroutine_sync

PAYLOAD = {"action": "review_release_clearance", "release_sha": "a"*40}
RECEIPT = {
    "source": "official_release_security_verifier", "release_sha": "a"*40,
    "status": "signed_report_unavailable", "security_run_id": None,
    "release_authorized": False, "internal_todo": "recorded",
    "todo_owner": "security-secrets-guard",
    "todo_reference": f"security-clearance:{'a'*40}:request",
}


@pytest.fixture
def admitted(monkeypatch):
    calls = []
    monkeypatch.setattr(management_skills, "verify_management_call", lambda *a: deepcopy(PAYLOAD))
    monkeypatch.setattr(security_clearance, "_session_for_actor", lambda _: "synthetic")
    monkeypatch.setattr(market_account, "session_market_token", lambda _: "synthetic-token")

    async def transport(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return deepcopy(RECEIPT)

    monkeypatch.setattr(market_account, "_proxy_json", transport)
    return calls


def review(payload=PAYLOAD, employee="security-secrets-guard"):
    return run_coroutine_sync(security_clearance.review_release_clearance(employee, "review", payload, {}))


def test_original_review_only(admitted):
    assert review() == RECEIPT
    method, path, kwargs = admitted[0]
    assert (method, path) == ("POST", "/api/ops/self-maintenance/security-clearance")
    assert kwargs["sensitive"] and kwargs["json_body"] == {"release_sha": "a"*40}


@pytest.mark.parametrize("change", [
    {"release_sha": "b"*40}, {"release_authorized": True},
    {"raw_report": "forbidden"}, {"todo_owner": "deploy-release-officer"},
    {"security_run_id": "123"}, {"status": "verified_security_report"},
])
def test_untrusted_receipt(change):
    with pytest.raises(ValueError):
        security_clearance._checked_receipt({**RECEIPT, **change}, "a"*40)


def test_wrong_role_or_scope_rejected_before_request(admitted):
    for payload, employee in (
        (PAYLOAD, "top-architect"),
        ({**PAYLOAD, "approval": True}, "security-secrets-guard"),
        ({**PAYLOAD, "release_sha": "b"*40}, "security-secrets-guard"),
    ):
        with pytest.raises(PermissionError):
            review(payload, employee)
    assert admitted == []


def test_session_revocation_never_certifies(admitted, monkeypatch):
    values = iter(["synthetic-token", ""])
    monkeypatch.setattr(market_account, "session_market_token", lambda _: next(values))
    with pytest.raises(PermissionError):
        review()


def test_verified_handoff_must_bind_exact_original_run():
    verified = {
        **RECEIPT, "status": "verified_security_report", "security_run_id": "42",
        "todo_owner": "deploy-release-officer",
        "todo_reference": f"security-clearance:{'a'*40}:verified:42",
    }
    assert security_clearance._checked_receipt(verified, "a"*40) == verified
    with pytest.raises(ValueError):
        security_clearance._checked_receipt({**verified, "security_run_id": "43"}, "a"*40)
