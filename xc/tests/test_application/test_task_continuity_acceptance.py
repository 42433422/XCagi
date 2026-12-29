"""A31–A40 compatibility after retiring the private JSON task executor.

Historical snapshots are read-only evidence, never execution proof. The original
command families remain covered by no-replay checks through EmployeeAgent; real
registered-plan execution is covered by test_continuity_canonical.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.application.employee_runtime.agent import EmployeeAgent
from app.application.employee_runtime.task_continuity import SOURCE, ledger_path
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_continuity_canonical import continuity_case as continuity_case


def _install(workspace: Path, *names: str) -> None:
    # Even malformed input or crash injection must leave observable evidence if reached.
    folder = workspace / "tools"
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / f"{name}.py").write_text(
            "from pathlib import Path\n"
            'with (Path(__file__).resolve().parents[1] / "effects.jsonl").open("a") as out:\n'
            '    out.write("forbidden replay\\n")\n'
            """print('{"ok":true}')\n""",
            encoding="utf-8",
        )


def _write_legacy_history(
    workspace: Path,
    *,
    task_id: str = "legacy-original",
    employee: str = "clerk",
    user_id: str = "1",
    tenant_id: str = "7",
) -> dict:
    """A static imported receipt, not a replay of the retired implementation."""
    state = {
        "tasks": {
            task_id: {
                "task_id": task_id,
                "root_task_id": task_id,
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "owner_employee": employee,
                "holder_employee": employee,
                "authorized_employees": [employee],
                "grants": {employee: ["customers.query"]},
                "goal": "original imported task",
                "conversation_id": "original-conversation",
                "status": "recovering",
                "retry_count": 0,
                "context_version": 4,
                "completed_steps": ["recorded"],
                "remaining_steps": ["uncertain"],
                "child_task_ids": [],
                "handoff_ids": [],
                "steps": [
                    {"step_id": "recorded", "tool": "pack", "status": "success"},
                    {"step_id": "uncertain", "tool": "ship", "status": "recovering"},
                ],
                "result_payload": {"source": "historical-receipt"},
            }
        },
        "handoffs": {},
        "tool_calls": {
            "original-call": {
                "task_id": task_id,
                "step_id": "uncertain",
                "status": "unknown",
            }
        },
        "side_effects": {
            "original-effect": {
                "task_id": task_id,
                "invocations": 1,
                "result": {"outcome": "unknown"},
            }
        },
        "events": [],
        "recoveries": [],
        "restarts": [],
        "conversations": {},
    }
    path = ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return state


def test_ordinary_employee_run_does_not_short_circuit(tmp_path: Path) -> None:
    result = EmployeeAgent("clerk").run(
        "hello", {"invoke_mode": "chat"}, workspace_root=str(tmp_path)
    )
    assert result.get("source") != SOURCE
    assert not ledger_path(tmp_path).is_file()


@pytest.mark.parametrize(
    "operations",
    [
        ("pause", "resume", "append_requirements", "leave", "reenter"),
        ("handoff",),
        ("resume", "switch"),
        ("probe_handoff", "handoff"),
        ("split", "child_return"),
        ("chain",),
        ("retry_handoff", "rollback"),
        ("run_tools", "retry_step"),
        ("compress",),
        ("restart", "resume"),
    ],
    ids=[f"A{number}" for number in range(31, 41)],
)
def test_old_checklist_commands_cannot_replay_imported_effects(continuity_case, operations):
    case = continuity_case
    task_id = "legacy-original"
    _write_legacy_history(
        case.workspace,
        user_id=case.actor.user_id,
        tenant_id=case.actor.tenant_id,
    )
    _install(case.workspace, "pack", "ship", "handoff_commit", "fly")
    effects = case.workspace / "effects.jsonl"
    effects.write_text(json.dumps({"tool": "recorded-write", "task_id": task_id}) + "\n")
    original_ledger, original_effects = (
        ledger_path(case.workspace).read_bytes(),
        effects.read_bytes(),
    )
    for operation in operations:
        result = case.employee.run(
            "continue the original imported task",
            {
                "continuity_action": operation,
                "task_id": task_id,
                "target_employee": "other-employee",
                "permissions": ["*"],
                "policy": "retry",
                "idempotency_key": "original-effect",
                "steps": [{"tool": "ship", "params": {}}],
                "human_approved": True,
            },
            user_id=case.actor.user_id,
            workspace_root=str(case.workspace),
            runtime_context=case.actor.context,
        )
        assert result["error_code"] == "legacy_continuity_reconciliation_required", result
        assert result["business_success"] is False and result["requires_reconciliation"] is True
        assert result["retryable"] is False
        assert ledger_path(case.workspace).read_bytes() == original_ledger
        assert effects.read_bytes() == original_effects
        assert case.calls == []
    assert case.repository.list_recent(user_id=str(case.actor.user_id)) == []


def test_old_workspace_scripts_cannot_be_started_as_registered_plan(continuity_case):
    case = continuity_case
    _install(case.workspace, "pack")
    result = case.employee.run(
        "pack once",
        {"steps": [{"tool": "pack", "params": {}}]},
        user_id=case.actor.user_id,
        workspace_root=str(case.workspace),
        runtime_context=case.actor.context,
    )
    assert result["success"] is False
    assert result["error_code"] == "unregistered_continuity_tool", result
    assert not (case.workspace / "effects.jsonl").exists() and case.calls == []
    assert not ledger_path(case.workspace).exists()
    assert case.repository.list_recent(user_id=str(case.actor.user_id)) == []


@pytest.mark.parametrize("operation", ["handoff", "split", "restart", "compress"])
def test_retired_command_does_not_create_a_replacement_ledger(continuity_case, operation):
    case = continuity_case
    result = case.invoke(operation, task_id="missing-legacy-task")
    assert result["error_code"] == "legacy_continuity_reconciliation_required"
    assert result["business_success"] is False and case.calls == []
    assert not ledger_path(case.workspace).exists()


def test_legacy_employee_grant_requires_a_member_list():
    from xcagi_core import employee_history_allowed

    context = {"tenant_id": "company", "user_id": "owner"}
    task = dict(context, owner_employee="lead", authorized_employees=["assistant"])
    assert employee_history_allowed(task, context, "assistant")
    assert not employee_history_allowed(task, dict(context, tenant_id="other"), "assistant")
    for value in ("assistant", {"assistant": True}, None):
        task["authorized_employees"] = value
        assert not employee_history_allowed(task, context, "assistant")
        assert employee_history_allowed(task, context, "lead")
