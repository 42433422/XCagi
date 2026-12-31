"""Real original engineering SQL approval and Git patch receipt, synthetic data only."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from tests.test_application.test_xiaox_admin_engineering import (
    _ACTION,
    _approve_and_dispatch,
    _invoke,
)
from tests.test_application.test_xiaox_admin_engineering import (
    engineering_chat as engineering_chat,
)
from tests.test_application.test_xiaox_admin_engineering import (
    trusted_actor as trusted_actor,
)

PACK = Path(__file__).resolve().parents[2] / "mods_admin/_employees/top-architect"
PATCH = (
    "diff --git a/total.py b/total.py\n--- a/total.py\n+++ b/total.py\n"
    "@@ -1,2 +1,2 @@\n def total(items):\n-    return 0\n+    return sum(items)\n"
)


def test_fullstack_candidate_runs_original_approved_host_action(
    engineering_chat, monkeypatch
):
    from app.application.super_employee import engineering

    spec = importlib.util.spec_from_file_location(
        "fullstack_candidate_entry", PACK / "backend/employees/top_architect.py"
    )
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    result = worker.run(
        {
            "action": "prepare_development_candidate",
            "architecture": {
                "workspace_id": "xcmax",
                "task": "修复项目的求和函数并运行测试",
                "allowed_paths": ["total.py"],
                "patch": PATCH,
            },
        },
        {},
    )
    assert result["status"] == "awaiting_host_approval"
    request = result["engineering_request"]
    assert request["tool_id"] == "super_employee" and request["action"] == "develop"
    params = request["params"]
    chat = engineering_chat
    monkeypatch.setattr(
        engineering, "_edit", lambda *args: pytest.fail("unapproved extra edit")
    )
    # The original fixture verifies genuine project tests in a local synthetic
    # worktree; this is not a test of the production Codex sandbox itself.
    monkeypatch.setattr(
        engineering,
        "_verify_process",
        lambda cli, cwd, cmd, out: (
            subprocess.run(
                cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, check=False
            ).returncode
        ),
    )
    receipt = _invoke(
        chat.bridge,
        chat.token,
        "execute_action",
        {**_ACTION, "call_id": "top-architect-original-candidate", "params": params},
    )
    assert receipt["pending_approval"]
    child = chat.repository.get(receipt["run_id"])
    assert child.steps[0].params == params and not child.tool_calls
    assert not chat.queue.claim("engineering-worker", lease_seconds=60)
    _approve_and_dispatch(chat, child)
    actual = chat.repository.get(child.run_id)
    assert actual.status == "completed", actual.to_dict()
    [receipt_file] = (chat.project / ".git" / "xcagi-engineering").glob(
        "*/receipt.json"
    )
    evidence = json.loads(receipt_file.read_text())["result"]
    assert evidence["success"] and not evidence["published"]
    assert evidence["changed_files"] == ["total.py"]
    assert evidence["verification"][0]["exit_code"] == 0
    assert "return sum(items)" in subprocess.check_output(
        ["git", "show", evidence["commit"] + ":total.py"], cwd=chat.project, text=True
    )
    assert (
        chat.project / "total.py"
    ).read_text() == "def total(items):\n    return 0\n"


def prepare(**fields):
    spec = importlib.util.spec_from_file_location(
        "fullstack_no_patch", PACK / "backend/employees/top_architect.py"
    )
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    return worker.run(
        {"action": "prepare_development_task", "architecture": fields}, {}
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"publish": True},
        {"command": "arbitrary"},
        {"allowed_paths": ["total.py"]},
        {"patch": "fake"},
    ],
)
def test_reject_expanded_fields(extra):
    assert not prepare(workspace_id="xcmax", task="test", **extra)["ok"]


def test_original_no_patch_sql_git(engineering_chat, monkeypatch):
    from app.application.super_employee import engineering

    result = prepare(
        workspace_id="xcmax",
        task="Fix synthetic arithmetic defect and run original tests",
    )
    assert result["status"] == "awaiting_host_approval"
    req = result["engineering_request"]
    params = req["params"]
    assert "patch" not in params and params["publish"] is params["open_pr"] is False
    calls = []

    def fixture_editor(cli, cwd, task):
        calls.append(task)
        assert cwd != engineering_chat.project
        (cwd / "total.py").write_text("def total(items):\n    return sum(items)\n")

    monkeypatch.setattr(engineering, "_edit", fixture_editor)
    monkeypatch.setattr(
        engineering,
        "_verify_process",
        lambda cli, cwd, cmd, out: (
            subprocess.run(
                cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, check=False
            ).returncode
        ),
    )
    chat = engineering_chat
    rec = _invoke(
        chat.bridge,
        chat.token,
        "execute_action",
        {**_ACTION, "call_id": "top-architect-no-patch-fixture", "params": params},
    )
    assert rec["pending_approval"] and not calls
    child = chat.repository.get(rec["run_id"])
    assert not child.tool_calls
    assert not chat.queue.claim("engineering-worker", lease_seconds=60)
    _approve_and_dispatch(chat, child)
    actual = chat.repository.get(child.run_id)
    assert actual.status == "completed", actual.to_dict()
    [receipt_file] = (chat.project / ".git" / "xcagi-engineering").glob(
        "*/receipt.json"
    )
    evidence = json.loads(receipt_file.read_text())["result"]
    assert (
        calls == [params["task"]] and evidence["success"] and not evidence["published"]
    )
    assert (
        evidence["changed_files"] == ["total.py"]
        and evidence["verification"][0]["exit_code"] == 0
    )
    assert "return sum(items)" in subprocess.check_output(
        ["git", "show", evidence["commit"] + ":total.py"], cwd=chat.project, text=True
    )
    assert (
        chat.project / "total.py"
    ).read_text() == "def total(items):\n    return 0\n"


def test_ticket_issue_pr_revision_are_in_original_management_capability_catalog(engineering_chat):
    chat = engineering_chat
    description = chat.bridge.invoke(chat.token, "capability_describe", _ACTION)["capability"]
    fields = description["input_schema"]["properties"]
    assert set(fields["operation"]["enum"]) >= {
        "change", "verify", "publish_issue", "close_issue"
    }
    assert fields["revision"]["required"] == [
        "prior_run_id", "expected_head_sha", "expected_pr_number"
    ]
    assert "ticket_id" in fields and "public_title" in fields and "public_body" in fields
    assert "expected_issue_number" in fields
    assert description["approval_required"] and description["risk"] == "high"
    assert not description["read_only"] and not description["idempotent"]
    assert not chat.queue.claim("engineering-worker", lease_seconds=60)
