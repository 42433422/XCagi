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
