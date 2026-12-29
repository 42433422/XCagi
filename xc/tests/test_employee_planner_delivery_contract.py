"""Installed employee delivery and authoritatively published MCP execution contracts."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_employee_planner_bridge import employee_mods_root as employee_mods_root


def test_execute_installed_excel_employee_inline_table_real_artifact(
    employee_mods_root, tmp_path, monkeypatch, trusted_actor
):
    """Exercise the actual installed test pack, original actor/run receipt and workbook bytes."""
    from io import BytesIO

    from openpyxl import load_workbook

    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee
    from app.infrastructure.mods.package import compute_directory_hash
    from app.infrastructure.tenant_scope import tenant_scope
    from app.mod_sdk.employee_tool_registry import invalidate_employee_tool_cache

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    pack_id = "excel-generate-employee"
    pack = employee_mods_root / pack_id
    shutil.copytree(Path(__file__).parents[1] / "mods" / "_employees" / pack_id, pack)
    # Existing test-only installed-pack receipt protocol; no production signature.
    receipt = {"schema_version": 1, "signature_verified": True,
               "content_sha256": compute_directory_hash(str(pack))}
    (pack / ".xcagi-install-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    invalidate_employee_tool_cache()
    owner = trusted_actor()
    params = {
        "employee_id": pack_id,
        "task": "Generate an isolated synthetic two-row workbook",
        "input": {"action": "convert", "table_json": {
            "columns": ["Item", "Qty"],
            "rows": [{"Item": "DEMO-A", "Qty": 2}, {"Item": "DEMO-B", "Qty": 3}],
        }, "output_relpath": "outputs/synthetic.xlsx"},
    }
    step = AgentStep(node_id="synthetic-excel", tool_id="employee", action="execute", params=params)
    call = ToolCall(step_id=step.step_id, node_id=step.node_id,
                    tool_id=step.tool_id, action=step.action, params=params)
    run = AgentRun(str(owner.user_id), params["task"], status="running",
                   steps=[step], tool_calls=[call],
                   metadata={"runtime_context": owner.context})
    repository = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    with tenant_scope(owner.tenant_id):
        repository.save(run)
        original = repository.get(run.run_id).tool_calls[0]
        context = {**owner.context, "run_id": run.run_id, "step_id": original.step_id,
                   "node_id": original.node_id, "call_id": original.call_id,
                   "input_sha256": canonical_hash(original.params)}
        result = _registered_router_employee("execute", params, context, "normal", "")
    assert result["success"], result
    [artifact] = result["artifacts"]
    assert artifact["metadata"]["run_id"] == run.run_id
    assert artifact["metadata"]["owner_user_id"] == str(owner.user_id)
    assert artifact["metadata"]["tenant_id"] == str(owner.tenant_id)
    assert artifact["metadata"]["call_id"] == original.call_id
    assert artifact["metadata"]["params_sha256"] == canonical_hash(original.params)
    workbook = load_workbook(BytesIO(read_verified_run_file(run.run_id, artifact)), read_only=True)
    try:
        assert list(workbook.active.values) == [
            ("Item", "Qty"), ("DEMO-A", 2), ("DEMO-B", 3),
        ]
    finally:
        workbook.close()


@pytest.mark.parametrize("case", ["success", "scope", "empty", "revoked", "uninstalled", "unknown", "approval", "plan"])
def test_mcp_employee_list_publishes_fresh_execution_contract(
    employee_mods_root, tmp_path, monkeypatch, trusted_actor, case,
):
    """A genuine employee listing leads to the authorized Excel contract, not a failed write."""
    from io import BytesIO

    from openpyxl import load_workbook

    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.infrastructure.mods.package import compute_directory_hash
    from app.mod_sdk.employee_tool_registry import invalidate_employee_tool_cache
    from tests.test_application.test_xiaox_mcp_tools import _mcp_client, _tool_call
    from tests.test_application.test_xiaox_tools import _make_bridge, _new_goal

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    pack_id = "excel-generate-employee"
    pack = employee_mods_root / "_employees" / pack_id
    shutil.copytree(Path(__file__).parents[1] / "mods" / "_employees" / pack_id, pack)
    receipt = {"schema_version": 1, "signature_verified": True,
               "content_sha256": compute_directory_hash(str(pack))}
    (pack / ".xcagi-install-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    invalidate_employee_tool_cache()
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="write", customer_names=(),
        extra_permissions=("employee.list", "employee.execute"), direct=True,
        message="Generate a synthetic workbook with the installed employee.",
    )
    params = {
        "employee_id": pack_id,
        "task": "Generate an isolated synthetic two-row workbook",
        "input": {"action": "convert", "table_json": {
            "columns": ["Item", "Qty"],
            "rows": [{"Item": "DEMO-A", "Qty": 2}, {"Item": "DEMO-B", "Qty": 3}],
        }, "output_relpath": "outputs/synthetic.xlsx"},
    }
    if case == "scope":
        run, grant = _new_goal(setup, "List staff", kind="read", allowed_actions=["employee.list"])
    else:
        run, grant = setup.run, setup.grant
    if case == "empty":
        pack.rename(tmp_path / "uninstalled")
        invalidate_employee_tool_cache()
    if case == "plan":
        from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY

        def plan_mode(current, _metadata):
            current.metadata["runtime_context"][CONTEXT_KEY] = "plan"
            current.metadata["runtime_execution_mode"] = "plan"
        setup.store.update(run.run_id, plan_mode)

    with _mcp_client(setup, run.run_id, grant.mcp_token) as (client, headers):
        def call(i, name, **args):
            return _tool_call(client, headers, i, name, **args)["structuredContent"]

        call(1, "capability_describe", tool_id="employee", action="list")
        listed = call(2, "execute_action", tool_id="employee", action="list", params={})
        assert listed["success"] and listed["status"] == "completed", listed
        if case in {"scope", "empty"}:
            assert "employee_execution_contract" not in listed
            assert "receipt_detail" not in listed
            assert "result_manifest" in listed and "call_receipts" in listed
            return
        assert pack_id in {row["employee_id"] for row in listed["tool_calls"][0]["output"]["data"]}
        assert "employee_execution_contract" in listed, listed
        assert listed["employee_execution_contract"]["tool_id"] == "employee", listed
        assert listed["employee_execution_contract"]["action"] == "execute"
        if case == "success":
            from app.infrastructure.xiaox.tools import _employee_list_model_view

            # Independent original receipt lookup uses the actual same MCP wire.
            # It does not issue a fresh employee.list or change its business result.
            full = call(30, "task_evidence", call_id=listed["call_id"])
            assert full["call_id"] == listed["call_id"]
            assert full["tool_calls"][0]["output"] == listed["tool_calls"][0]["output"]
            assert full["verification"] == listed["verification"]
            assert {"result_manifest", "call_receipts"} <= set(full)
            assert "metadata" in full["tool_calls"][0]
            assert "metadata" not in listed["tool_calls"][0]
            assert not {"result_manifest", "call_receipts"} & set(listed)
            assert listed["receipt_detail"] == {"tool": "task_evidence", "call_id": full["call_id"]}
            prior = {
                **full, "employee_execution_contract": listed["employee_execution_contract"],
                "next_step": listed["next_step"],
            }
            before = json.dumps(prior, ensure_ascii=False, separators=(",", ":")).encode()
            projected = _employee_list_model_view(prior)
            after = json.dumps(projected, ensure_ascii=False, separators=(",", ":")).encode()
            print(f"employee.list original+published contract bytes={len(before)}, model view bytes={len(after)}")
            assert len(after) < len(before)
            assert json.dumps(prior, ensure_ascii=False, separators=(",", ":")).encode() == before
            assert projected["employee_execution_contract"] == prior["employee_execution_contract"]
            assert projected["tool_calls"][0]["output"] == prior["tool_calls"][0]["output"]
            assert "result_manifest" in setup.store.get(run.run_id).metadata["calls"][listed["call_id"]]["receipt"]
            for refusal in (
                {**prior, "reconciliation_required": True},
                {**prior, "pending_approval": True},
                {**prior, "needs_user_input": True},
                {**prior, "status": "unknown"},
                {**prior, "success": False, "error_code": "permission_denied"},
                {**prior, "execution_receipt_verified": 1},
                {**prior, "tool_calls": prior["tool_calls"] * 2},
                {**prior, "employee_execution_contract": {}},
                {**prior, "employee_execution_contract": {
                    **prior["employee_execution_contract"], "action": "list",
                }},
            ):
                assert _employee_list_model_view(refusal) is refusal
        if case in {"unknown", "approval", "revoked", "uninstalled"}:
            original = dict(listed)
            original.pop("employee_execution_contract", None)
            if case == "unknown":
                original["reconciliation_required"] = True
            if case == "approval":
                original["pending_approval"] = True
            if case == "uninstalled":
                pack.rename(tmp_path / "uninstalled")
                invalidate_employee_tool_cache()
            if case == "revoked":
                from app.db.models.permission import Role

                with setup.actor.factory.begin() as db:
                    role = db.query(Role).filter_by(name="user").one()
                    assert "employee.execute" in {p.code for p in role.permissions}
                    role.permissions = [p for p in role.permissions if p.code != "employee.execute"]
            binding = setup.store.get(run.run_id)
            actual = setup.bridge._employee_list_contract(binding, original)
            assert "employee_execution_contract" not in actual
            if case != "revoked":
                return
        generated = call(3, "execute_action", tool_id="employee", action="execute", params=params)
        if case in {"revoked", "plan"}:
            assert generated["success"] is False
            assert generated.get("error_code") in {"permission_denied", "execution_mode_plan_blocked"}, generated
            calls = setup.store.get(run.run_id).metadata["calls"]
            assert {row["action"] for row in calls.values()} == {"list"}
            return
        # Publication does not confer approval. Use the normal isolated signed
        # owner approval and SQL worker queue for the file-generating action.
        assert generated["pending_approval"] is True, generated
        assert not generated["success"]
        from app.application.agent_orchestrator.approval_grant import issue_approval_grant
        from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
        from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
        from app.application.agent_orchestrator.task_execution_sql_repository import (
            SQLAlchemyTaskExecutionRepository,
        )
        repository = setup.store.repository
        queue = SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)
        child = repository.get(generated["run_id"])
        original_call_id = generated["call_id"]
        approval = issue_approval_grant(child, principal_id=str(setup.actor.user_id))
        approve_and_enqueue(
            repository, queue, run_id=child.run_id, token=approval["grant"],
            principal_id=str(setup.actor.user_id), runtime_context=setup.actor.context,
            authenticated_actor_binding=setup.actor.context["_actor_authorization"],
        )
        worker = "isolated-excel-worker"
        execution = queue.claim(worker, run_id=child.run_id, lease_seconds=120)
        assert execution is not None
        AgentTaskDispatcher(
            execution_repository=queue, run_repository=repository,
            orchestrator_factory=lambda _: setup.bridge.orchestrator,
        )._execute_claim(execution, worker)
        generated = call(4, "task_evidence", call_id=original_call_id)
        assert generated["success"] and generated["status"] == "completed", generated
        [artifact] = generated["artifacts"]
        assert artifact["metadata"]["owner_user_id"] == str(setup.actor.user_id)
        assert artifact["metadata"]["tenant_id"] == str(setup.actor.tenant_id)
        workbook = load_workbook(BytesIO(read_verified_run_file(artifact["metadata"]["run_id"], artifact)), read_only=True)
        try:
            assert list(workbook.active.values) == [("Item", "Qty"), ("DEMO-A", 2), ("DEMO-B", 3)]
        finally:
            workbook.close()
