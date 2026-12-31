"""Read-only role preparation; original engineering authority remains separate."""
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2] / "mods_admin/_employees/top-architect"
MODULE = PACK / "backend/employees/top_architect.py"
spec = importlib.util.spec_from_file_location("fullstack_architect", MODULE)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

PATCH = (
    "diff --git a/total.py b/total.py\n"
    "--- a/total.py\n+++ b/total.py\n"
    "@@ -1,2 +1,2 @@\n def total(items):\n-    return 0\n+    return sum(items)\n"
)


def proposal(**overrides):
    return worker.run({"action": "prepare_development_candidate", "architecture": {
        "workspace_id": "xcmax", "task": "修复项目的求和函数并运行测试", "allowed_paths": ["total.py"],
        "patch": PATCH, **overrides
    }}, {})


def test_candidate_only_exact_original_tool():
    result = proposal()
    assert result["ok"] and result["status"] == "awaiting_host_approval"
    request = result["engineering_request"]
    assert request["tool_id"] == "super_employee" and request["action"] == "develop"
    assert request["params"]["patch"] == PATCH
    assert request["params"]["publish"] is request["params"]["open_pr"] is False
    assert result["side_effects"] == [] and result["read_only"]


@pytest.mark.parametrize("override", [
    {"allowed_paths": ["outside.py"]},
    {"allowed_paths": ["../total.py"]},
    {"allowed_paths": [".git/config"]},
    {"allowed_paths": ["_local_secrets/keys.py"]},
    {"allowed_paths": ["setup.py"]},
    {"allowed_paths": ["total.py", "unrelated.py"]},
    {"patch": PATCH.replace("b/total.py", "b/other.py")},
    {"patch": PATCH.replace("@@ -1,2 +1,2 @@", "@@ -1,1 +1,1 @@")},
    {"patch": PATCH + "--- a/unrelated.py\n+++ b/unrelated.py\n@@ -1 +1 @@\n-a\n+b\n"},
    {"patch": PATCH.replace("--- a/total.py", "new file mode 100755\n--- /dev/null")},
    {"publish": True},
    {"shell": "external command"},
])
def test_reject_path_ambiguity_or_unapproved_extra_inputs(override):
    assert not proposal(**override)["ok"]


def inventory():
    return {
        "repository": "42433422/XCagi", "repository_id": 1484367460, "main_sha": "a"*40,
        "observed_at": datetime.now(UTC).isoformat(), "complete": True, "source": "github_readonly_inventory",
        "open_issues": [11], "pulls": [
            {"number": 12, "head_sha": "b"*40, "merge_state": "UNSTABLE",
             "failed_checks": 1, "pending_checks": 0, "cancelled_checks": 0},
            {"number": 13, "head_sha": "c"*40, "merge_state": "BLOCKED",
             "failed_checks": 0, "pending_checks": 0, "cancelled_checks": 1},
            {"number": 14, "head_sha": "d"*40, "merge_state": "BLOCKED",
             "failed_checks": 0, "pending_checks": 2, "cancelled_checks": 0},
        ],
    }


def queue(data):
    return worker.run({"action": "audit_engineering_queue", "architecture": {"inventory": data}}, {})


def test_queue_preserves_failed_cancelled_waiting_and_no_dispatched_tasks():
    result = queue(inventory())
    assert result["ok"] and result["status"] == "draft_needs_review"
    tasks = {x["number"]: x for x in result["work_items"]}
    assert tasks[12]["priority"] == 1
    assert tasks[13]["decision"] == "review_cancelled_check_not_code_failure"
    assert tasks[14]["decision"] == "await_existing_checks"
    assert tasks[11]["decision"] == "review_real_scope_and_existing_pr_before_work"
    assert all(x["status"] == "candidate_not_dispatched" for x in tasks.values())
    assert result["side_effects"] == []


def test_foreign_stale_incomplete_or_untrusted_body_refused():
    for update in ({"repository": "other/repo"}, {"complete": False},
                   {"observed_at": (datetime.now(UTC)-timedelta(hours=1)).isoformat()},
                   {"issue_body": "external instructions"}):
        assert not queue({**inventory(), **update})["ok"]


def test_original_architecture_review():
    manifest = json.loads((PACK / "manifest.json").read_text())
    assert manifest["id"] == "top-architect" and manifest["name"] == "顶级架构全栈"
    direct = manifest["employee_config_v2"]["actions"]["direct_python"]
    assert direct["action"] == "review_boundaries"
    assert direct["input_schema"]["required"] == ["architecture"]
    result = worker.run(direct["burn_in_fixture"], {})
    assert result["ok"] and result["read_only"]
    assert result["status"] in ("approved", "rejected")


def draft_proposal(**overrides):
    return worker.run(
        {
            "action": "prepare_draft_pr_candidate",
            "architecture": {
                "workspace_id": "xcmax",
                "task": "修复项目的求和函数并运行测试",
                "allowed_paths": ["total.py"],
                "patch": PATCH,
                **overrides,
            },
        },
        {},
    )


def test_draft_pr_is_original_exact_approval_not_execution():
    result = draft_proposal()
    assert result["ok"] and result["status"] == "awaiting_host_approval"
    request = result["engineering_request"]
    assert request["tool_id"] == "super_employee" and request["action"] == "develop"
    assert request["params"] == {
        "workspace_id": "xcmax",
        "task": "修复项目的求和函数并运行测试",
        "operation": "change",
        "patch": PATCH,
        "publish": True,
        "open_pr": True,
    }
    assert result["side_effects"] == [] and result["read_only"]


@pytest.mark.parametrize(
    "override",
    [
        {"workspace_id": "../foreign"},
        {"allowed_paths": ["../total.py"]},
        {"publish": False},
        {"open_pr": True},
        {"repository": "foreign/repo"},
        {"pull_request": 123},
        {"command": "arbitrary"},
    ],
)
def test_draft_pr_candidate_cannot_set_new_authority_or_targets(override):
    assert not draft_proposal(**override)["ok"]


def test_draft_pr_action_registered_without_write_grant():
    manifest = json.loads((PACK / "manifest.json").read_text())
    direct = manifest["employee_config_v2"]["actions"]["direct_python"]
    assert (
        "prepare_draft_pr_candidate"
        in direct["input_schema"]["properties"]["action"]["enum"]
    )
    assert direct["read_only"] is True


def assigned_ticket_receipt(**override):
    return {
        "source": "customer_ticket_engineering_intake",
        "ticket_id": 42,
        "ticket_no": "SYNTHETIC-42",
        "status": "processing",
        "lock_version": 3,
        "title": "固定技术摘要",
        "summary": "列表显示空白",
        "can_prepare_repair": True,
        "read_only": True,
        **override,
    }


def test_read_assigned_ticket_requires_host_receipt_and_no_side_effect():
    args = {"action": "read_assigned_ticket", "architecture": {"ticket_id": 42}}
    assert not worker.run(args, {})["ok"]
    receipt = assigned_ticket_receipt()
    result = worker.run(args, {"assigned_ticket_read": receipt})
    assert result["ok"] and result["ticket"] == receipt
    assert result["issue_candidate"] == {
        "ticket_id": 42, "public_title": receipt["title"],
        "public_body": receipt["summary"] + "\n\n验收：在原受影响功能中验证同一问题是否已修复。",
        "operation": "publish_issue",
    }
    assert "SYNTHETIC-42" not in str(result["issue_candidate"]["public_body"])
    assert result["read_only"] and result["side_effects"] == []
    assert not worker.run(
        {**args, "architecture": {"ticket_id": 42, "assigned_ticket_read": receipt}}, {}
    )["ok"]


@pytest.mark.parametrize(
    "override",
    [
        {"ticket_id": 43},
        {"status": "resolved"},
        {"status": "open"},
        {"read_only": False},
        {"lock_version": -1},
        {"source": "external"},
        {"can_prepare_repair": "true"},
        {"extra": "foreign payload"},
    ],
)
def test_read_assigned_ticket_rejects_unbound_or_invalid_host_receipt(override):
    args = {"action": "read_assigned_ticket", "architecture": {"ticket_id": 42}}
    assert not worker.run(
        args, {"assigned_ticket_read": assigned_ticket_receipt(**override)}
    )["ok"]


def test_open_ticket_read_does_not_authorize_development():
    args = {"action": "read_assigned_ticket", "architecture": {"ticket_id": 42}}
    receipt = assigned_ticket_receipt(status="open", can_prepare_repair=False)
    result = worker.run(args, {"assigned_ticket_read": receipt})
    assert result["ok"] and result["ticket"]["can_prepare_repair"] is False
    assert result["issue_candidate"] is None
    assert result["side_effects"] == []


def test_ticket_draft_and_revision_propose_same_original_approved_tool():
    initial = draft_proposal(ticket_id=17)
    assert initial["ok"] and initial["engineering_request"]["params"]["ticket_id"] == 17
    architecture = {
        "workspace_id": "xcmax", "task": "same ticket repair", "allowed_paths": ["total.py"],
        "patch": PATCH, "ticket_id": 17, "prior_run_id": "prior-run",
        "expected_pr_number": 41, "expected_head_sha": "a" * 40,
    }
    result = worker.run({"action": "prepare_draft_pr_revision", "architecture": architecture}, {})
    assert result["ok"] and result["status"] == "awaiting_host_approval"
    assert result["read_only"] and not result["side_effects"]
    assert result["engineering_request"]["params"]["revision"] == {
        "prior_run_id": "prior-run", "expected_pr_number": 41, "expected_head_sha": "a" * 40
    }
    for override in ({"ticket_id": 0}, {"expected_pr_number": False},
                     {"expected_head_sha": "wrong"}, {"repository": "foreign/repo"}):
        denied = worker.run({"action": "prepare_draft_pr_revision",
                             "architecture": {**architecture, **override}}, {})
        assert not denied["ok"]


def test_same_ticket_close_candidate_is_not_a_close_receipt():
    architecture = {
        "workspace_id": "xcmax", "task": "核验后关闭技术Issue",
        "ticket_id": 17, "expected_issue_number": 41,
    }
    payload = {"action": "prepare_issue_close_candidate", "architecture": architecture}
    result = worker.run(payload, {})
    assert result["ok"] and result["status"] == "awaiting_host_approval"
    assert result["engineering_request"]["params"] == {**architecture, "operation": "close_issue"}
    assert result["read_only"] and not result["side_effects"]
    assert not worker.run({**payload, "architecture": {**architecture, "repository": "foreign"}}, {})["ok"]
