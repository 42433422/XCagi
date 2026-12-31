"""Engine Issue receipt adapter only; all network calls are isolated fixtures."""

import pytest

from app.application.super_employee import engineering_ticket_issue as issuer

REPO = "acme/registered"
BINDING = {"root": "/synthetic", "origin_sha256": "a" * 64}
APPROVED = {"request_id": "request-1", "workspace": BINDING}
PARAMS = {
    "workspace_id": "demo",
    "ticket_id": 42,
    "operation": "publish_issue",
    "public_title": "已脱敏技术摘要",
    "public_body": "列表显示为空白。\n\n验收：在原受影响功能中验证同一问题是否已修复。",
}


@pytest.fixture
def isolated(monkeypatch):
    calls = []
    issue = {}
    close = {}
    failure = {"lost": False}
    monkeypatch.setattr(issuer, "_repository", lambda _: (REPO, BINDING))

    def market(method, path, context, payload=None):
        calls.append((method, path, payload))
        assert path.startswith("/api/customer-service/tickets/42/github")
        if method == "POST" and path.endswith("/close"):
            assert payload == {"expected_issue_number": 17, "confirm_close": True}
            issue["state"] = "closed"
            close.update(
                {"status": "completed", "number": 17, "state": "closed", "observed_closed": True}
            )
        elif method == "POST":
            assert payload == {
                "title": PARAMS["public_title"],
                "body": PARAMS["public_body"],
                "confirm_public": True,
            }
            issue.update(
                {
                    "status": "completed",
                    "number": 17,
                    "state": "open",
                    "url": f"https://github.com/{REPO}/issues/17",
                    "public_content_sha256": issuer._public_digest(PARAMS),
                }
            )
        if method == "POST" and failure["lost"]:
            raise ValueError("synthetic lost response")
        return {
            "repository": REPO,
            "configured": True,
            "issue": dict(issue) if issue else None,
            "technical_close": dict(close) if close else None,
        }

    monkeypatch.setattr(issuer, "_market", market)
    return calls, issue, close, failure


def test_issue_publish_exact_digest_one_post_and_independent_readback(isolated):
    calls, issue, _, failure = isolated
    failure["lost"] = True  # Readback settles one uncertain write; no replay.
    approvals = []
    result = issuer.execute_ticket_issue(PARAMS, {}, APPROVED, lambda: approvals.append(True))
    assert result["success"] and result["issue_number"] == 17
    assert len(approvals) == 1 and sum(c[0] == "POST" for c in calls) == 1
    assert issuer.verify_ticket_issue(PARAMS, {}, "request-1", result)
    issue["public_content_sha256"] = "bad"
    assert not issuer.verify_ticket_issue(PARAMS, {}, "request-1", result)


def test_issue_close_only_expected_and_readback_keeps_old_publish_identity(isolated):
    calls, _, _, _ = isolated
    created = issuer.execute_ticket_issue(PARAMS, {}, APPROVED, lambda: None)
    close = {k: PARAMS[k] for k in ("workspace_id", "ticket_id")}
    close.update(operation="close_issue", expected_issue_number=18)
    assert not issuer.execute_ticket_issue(close, {}, APPROVED, lambda: None)["success"]
    assert sum(c[0] == "POST" for c in calls) == 1
    close["expected_issue_number"] = 17
    closed = issuer.execute_ticket_issue(close, {}, APPROVED, lambda: None)
    assert closed["success"] and closed["issue_state"] == "closed"
    assert sum(c[0] == "POST" for c in calls) == 2
    assert issuer.verify_ticket_issue(close, {}, "request-1", closed)
    assert issuer.verify_ticket_issue(PARAMS, {}, "request-1", created)


def test_issue_approval_revocation_stops_prior_to_mutation(isolated):
    calls, *_ = isolated

    def denied():
        raise PermissionError("revoked")

    result = issuer.execute_ticket_issue(PARAMS, {}, APPROVED, denied)
    assert not result["success"] and not any(c[0] == "POST" for c in calls)


def test_management_role_candidate_verifier_rejects_swapped_issue_target():
    from app.application.super_employee.engineering_candidate import verified_candidate

    architecture = {
        "workspace_id": "demo",
        "task": "close accepted ticket",
        "ticket_id": 42,
        "expected_issue_number": 17,
    }
    params = {
        "employee_id": "top-architect",
        "task": "propose closure",
        "input": {"action": "prepare_issue_close_candidate", "architecture": architecture},
    }
    proposal = {
        "ok": True,
        "read_only": True,
        "side_effects": [],
        "status": "awaiting_host_approval",
        "engineering_request": {
            "tool_id": "super_employee",
            "action": "develop",
            "params": {**architecture, "operation": "close_issue"},
        },
    }
    result = {
        "success": True,
        "employee_id": "top-architect",
        "data": {
            "success": True,
            "employee_id": "top-architect",
            "result": {
                "task": params["task"],
                "handlers": ["direct_python"],
                "outputs": [{"handler": "direct_python", "ok": True, "output": proposal}],
            },
        },
    }
    assert verified_candidate(params, result) == proposal["engineering_request"]["params"]
    proposal["engineering_request"]["params"]["expected_issue_number"] = 18
    assert verified_candidate(params, result) is None
