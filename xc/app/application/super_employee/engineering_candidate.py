"""Verify only the original management role's deterministic, effect-free proposals."""

from __future__ import annotations

import hashlib

_DRAFT = {
    "workspace_id",
    "task",
    "ticket_id",
    "allowed_paths",
    "patch",
}
_REVISION = {"prior_run_id", "expected_head_sha", "expected_pr_number"}
_CLOSE = {"workspace_id", "task", "ticket_id", "expected_issue_number"}


def engineering_candidate_action(employee_id, payload):
    if (
        employee_id != "top-architect"
        or not isinstance(payload, dict)
        or set(payload) != {"action", "architecture"}
        or not isinstance(payload["architecture"], dict)
    ):
        return False
    architecture = payload["architecture"]
    action = payload["action"]
    # Never broaden the management bypass to arbitrary employee actions or
    # unbound general coding; these are only one ticket's candidate proposals.
    expected = (
        _DRAFT
        if action == "prepare_draft_pr_candidate"
        else _DRAFT | _REVISION
        if action == "prepare_draft_pr_revision"
        else _CLOSE
        if action == "prepare_issue_close_candidate"
        else None
    )
    return bool(
        expected is not None
        and set(architecture) == expected
        and type(architecture.get("ticket_id")) is int
        and 0 < architecture["ticket_id"] < 2**63
    )


def verified_candidate(params, output):
    from app.application.admin_control.solution_reception import _direct_readonly_fact

    payload = params.get("input")
    if not engineering_candidate_action(params.get("employee_id"), payload):
        return None
    fact = _direct_readonly_fact(params, output)
    if not fact or fact.get("status") != "awaiting_host_approval":
        return None
    architecture = payload["architecture"]
    request = fact.get("engineering_request")
    if not isinstance(request, dict) or set(request) != {"tool_id", "action", "params"}:
        return None
    if (request["tool_id"], request["action"]) != ("super_employee", "develop"):
        return None
    if not isinstance(architecture.get("task"), str):
        return None
    if payload["action"] == "prepare_issue_close_candidate":
        expected = {
            **architecture,
            "task": architecture["task"].strip(),
            "operation": "close_issue",
        }
    else:
        expected = {
            key: architecture[key] for key in ("workspace_id", "task", "patch", "ticket_id")
        }
        expected.update(
            task=architecture["task"].strip(), operation="change", publish=True, open_pr=True
        )
        if payload["action"] == "prepare_draft_pr_revision":
            expected["revision"] = {key: architecture[key] for key in _REVISION}
        if (
            not isinstance(architecture["patch"], str)
            or fact.get("allowed_paths") != architecture["allowed_paths"]
            or fact.get("patch_sha256")
            != hashlib.sha256(architecture["patch"].encode()).hexdigest()
        ):
            return None
    if request["params"] != expected:
        return None
    return dict(expected)
