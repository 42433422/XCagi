"""Real signed workbook reader assignments through the existing approved MCP path."""

from __future__ import annotations

import hashlib
import json
import time
from io import BytesIO

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app.application.agent_orchestrator.attachment_inputs import resolve_attachment_inputs
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.task_conversation_store import TaskConversationStore
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract, canonical_digest
from app.domain.task_lifecycle.replanning import pin_planning_instructions
from app.domain.workbook_write_contract import WORKBOOK_READER
from app.fastapi_routes.platform_shell_routes import router as platform_shell_router
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.queued_runtime import admit_runtime_request, stage_queued_request
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import original_goal_runtime_config
from tests.fixtures.xiaox_http_runtime import inventory_route
from tests.fixtures.xiaox_workbook_runtime import approved_native_actions
from tests.fixtures.xiaox_workbook_runtime import workbook_runtime as workbook_runtime


def test_two_real_signed_reader_instances_overlap(
    workbook_runtime, trusted_actor, monkeypatch, tmp_path
):
    state = workbook_runtime
    actor = trusted_actor(
        role="isolated-reader-assignment",
        permissions=["employee.list", "employee.execute", "tool.excel_analysis.read"],
    )
    repo, store = state.repository, state.store
    message = "只读两个独立合成表，同时由专业表格读取员工各核对原数据，保持原文件不改。"
    session, turn = "real-readers-two", "reader-turn"
    app = FastAPI()
    app.include_router(platform_shell_router)
    uploads = []
    originals = {}
    with TestClient(app, headers=actor.headers) as client:
        for name, factor in (("north-fixture.xlsx", 1), ("south-fixture.xlsx", 2)):
            wb = Workbook()
            sheet = wb.active
            sheet.title = "Data"
            sheet.append(["item", "amount"])
            for i in range(1000):
                sheet.append([f"synthetic-{i}", i * factor])
            stream = BytesIO()
            wb.save(stream)
            wb.close()
            content = stream.getvalue()
            response = client.post(
                "/api/platform-shell/chat-office-file-upload",
                files={
                    "file": (
                        name,
                        content,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert response.status_code == 200
            upload = response.json()["data"]
            uploads.append(upload)
            originals[upload["upload_id"]] = (hashlib.sha256(content).hexdigest(), factor)
    context = {
        **actor.context,
        "execution_autonomy_level": 3,
        "chat_approval_mode": "manual",
        "local_user_id": actor.user_id,
        "session_id": session,
        "conversation_id": session,
        "turn_id": turn,
        "_conversation_revision": 0,
        "attachment_upload_ids": [u["upload_id"] for u in uploads],
    }
    parent = AgentRun(str(actor.user_id), message, status="running")
    parent.metadata.update(
        runtime_type="xiaox",
        runtime_completion_basis="receipts",
        runtime_completion_mode="auto",
        runtime_context=context,
    )
    with tenant_scope(actor.tenant_id):
        TaskConversationStore().save_message(
            session_id=session, user_id=actor.user_id, role="user", content=message
        )
        attachments = resolve_attachment_inputs(context)
    contract = build_goal_contract(parent, attachments=attachments)
    parent.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    repo.save(parent)
    runtime = original_goal_runtime_config(tmp_path / "readers-runtime")
    runtime.runtime_config.update(
        inventory_route().runtime_identity(), completion_basis="receipts", completion_mode="auto"
    )
    grant = store.create(parent.run_id, runtime_config=runtime.runtime_config)
    key = canonical_digest({"turn_id": turn, "owner": parent.user_id})

    def register(run, metadata):
        pin_planning_instructions(
            run, "Use original scoped read-only assignments.", source_sha=None, strategy_sha256=None
        )
        admit_runtime_request(run, key, "original", turn)
        stage_queued_request(run, key, {})
        run.status = "running"
        run.metadata["_xiaox_system_prompt"] = "继续原任务"
        metadata["deadline_at"] = time.time() + runtime.config.turn_timeout_seconds

    store.update(parent.run_id, register)
    bridge, _queue, _unused, approve = approved_native_actions(repo, store, actor, grant)
    desc = bridge.invoke(
        grant.mcp_token, "capability_describe", {"tool_id": "employee", "action": "execute"}
    )
    cap = desc["capability"]
    assert "input.assignments" in cap["description"]
    assert "upload_id" in cap["description"]
    assert "不能同时作为批次顶层入口" in cap["description"]
    assignments = [
        {
            "task_id": name,
            "employee_id": WORKBOOK_READER,
            "objective": f"读取{name}合成表，保留零值",
            "input": {"upload_id": u["upload_id"]},
            "depends_on": [],
        }
        for name, u in zip(("north", "south"), uploads, strict=True)
    ]
    # This is the same rejected form used by the real model: a dedicated
    # reader at the top level, local file names in two assignment nodes.
    from copy import deepcopy

    rejected_assignments = deepcopy(assignments)
    for row, filename in zip(
        rejected_assignments, ("north-fixture.xlsx", "south-fixture.xlsx"), strict=True
    ):
        row["input"] = {"file_path": filename}
    invalid = bridge.invoke(
        grant.mcp_token,
        "execute_action",
        {
            "tool_id": "employee",
            "action": "execute",
            "schema_digest": cap["schema_digest"],
            "call_id": "invalid-reader-batch",
            "params": {
                "employee_id": WORKBOOK_READER,
                "task": message,
                "input": {"assignments": rejected_assignments},
            },
        },
    )
    assert invalid["status"] == "not_started"
    assert invalid["error_code"] == "schema_validation_failed"
    assert "批次顶层 employee_id 不可使用专用办公文件员工" in invalid["message"]
    assert "upload_id" in invalid["message"]
    assert not store.get(parent.run_id).metadata.get("calls")
    # The real failed classroom chose the CSV reader as a batch root with valid
    # upload IDs in both nodes. All authoritative office routes must now decline
    # before admission; neither an approval nor an employee run is created.
    from types import SimpleNamespace

    from tests.test_application.test_xiaox_mcp_tools import _mcp_client, _tool_call

    previous_calls = set(store.get(parent.run_id).metadata.get("calls", {}))
    with _mcp_client(SimpleNamespace(store=store, bridge=bridge, run=parent, grant=grant)) as (client, headers):
        denied = _tool_call(
            client, headers, 1, "execute_action", tool_id="employee", action="execute",
            schema_digest=cap["schema_digest"], call_id="invalid-csv-batch",
            params={"employee_id": "csv-full-read-employee", "task": message, "input": {"assignments": assignments}},
        )["structuredContent"]
    assert denied["status"] == "not_started"
    assert denied["error_code"] == "employee_assignment_scope_denied", denied
    assert "批次顶层 employee_id 不可使用专用办公文件员工" in denied["message"]
    assert set(store.get(parent.run_id).metadata.get("calls", {})) == previous_calls
    outer = bridge.invoke(
        grant.mcp_token,
        "execute_action",
        {
            "tool_id": "employee",
            "action": "execute",
            "schema_digest": cap["schema_digest"],
            "call_id": "reader-batch",
            "params": {
                "employee_id": "excel-generate-employee",
                "task": message,
                "input": {"assignments": assignments},
            },
        },
    )
    assert outer["pending_approval"] is True
    child = approve(outer)
    assert len(child.tool_calls) == 1
    outer_call = child.tool_calls[0]
    data = outer_call.output["data"]
    assigned = repo.get(data["agent_run_id"])
    from datetime import datetime

    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.db.models.elt import EltUpload

    assert assigned is not None and assigned.status == "completed" and len(assigned.tool_calls) == 2
    assert len({c.node_id for c in assigned.tool_calls}) == 2
    assert all(
        c.params["employee_id"] == WORKBOOK_READER
        and c.status == "completed"
        and c.metadata["verification"]["accepted"]
        for c in assigned.tool_calls
    )
    first, second = assigned.tool_calls
    overlap = min(
        datetime.fromisoformat(first.finished_at), datetime.fromisoformat(second.finished_at)
    ) - max(datetime.fromisoformat(first.started_at), datetime.fromisoformat(second.started_at))
    print("REAL_WORKER_OVERLAP_SECONDS", overlap.total_seconds())
    assert overlap.total_seconds() > 0
    results = []
    for tool in assigned.tool_calls:
        uid = tool.params["input"]["upload_id"]
        artifacts = tool.output["artifacts"]
        assert len(artifacts) == 1
        content = read_verified_run_file(assigned.run_id, artifacts[0])
        factor = originals[uid][1]
        sheet = json.loads(content)["sheets"][0]
        cells = {(cell["row"], cell["col"]): cell["value"] for cell in sheet["cells"]}
        assert cells[2, 2] == 0 and cells[1001, 2] == 999 * factor
        with tenant_scope(actor.tenant_id), actor.factory() as db:
            import pathlib

            path = pathlib.Path(db.get(EltUpload, uid).storage_path)
            assert hashlib.sha256(path.read_bytes()).hexdigest() == originals[uid][0]
        results.append(factor)
        print(
            "REAL_SIGNED_READER_FILE",
            factor,
            "zero",
            cells[2, 2],
            "last",
            cells[1001, 2],
            "checks",
            [(v.get("source"), v.get("status")) for v in tool.metadata["verification"]["checks"]],
        )
    assert sorted(results) == [1, 2]
    assert child.status == "completed", child.error
    import pytest

    from app.application.agent_orchestrator.run_audit_scope import (
        _independently_verified_child,
        _native_child_run,
    )
    from app.application.agent_orchestrator.subtask_contracts import validate_run_contract_output
    from app.domain.task_lifecycle.agent_runtime_results import (
        base_runtime_result,
        classification_metadata,
        classify_runtime_result,
        completion_receipt,
    )
    from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

    assert _native_child_run(child) is False
    assert child.metadata.get("xiaox_runtime") == {}
    for runtime_type, binding in (("xiaox", {}), (None, {"generation": 1})):
        native = deepcopy(child)
        native.metadata.update(runtime_type=runtime_type, xiaox_runtime=binding)
        assert _native_child_run(native)
        with pytest.raises(ValueError):
            _independently_verified_child(native, repo.get, contracted=True)
    validate_run_contract_output(child)
    node = child.steps[0].node_id
    for value, code in (
        ("x" * 1_048_577, "contract_json_limit"),
        (None, "contract_output_invalid"),
    ):
        invalid = deepcopy(child)
        if value is None:
            invalid.final_output["node_outputs"][node]["message"] = 5
        else:
            invalid.final_output["node_outputs"][node]["data"]["oversized_business_field"] = value
        with pytest.raises(SubtaskContractError) as exc:
            validate_run_contract_output(invalid)
        assert exc.value.code == code
    assert _independently_verified_child(
        deepcopy(child), repo.get, contracted=True, require_business_completion=False
    )
    rows = store.receipt_snapshot(parent.run_id)
    batch = next(row["receipt"] for row in rows if row["action"] == "execute")
    print(
        "PARENT_RECEIPT",
        {key: batch.get(key) for key in ("status", "success", "verified", "message")},
        "MANIFEST",
        batch["result_manifest"]["state"],
        batch["result_manifest"]["complete"],
    )
    assert batch["status"] == "completed" and batch["verified"]
    from app.infrastructure.xiaox.model_gateway import native_context_budget
    from app.infrastructure.xiaox.policy import ModelRoute

    route = ModelRoute(
        base_url="http://127.0.0.1:9876/v1",
        model="fixture-model",
        provider_id="fixture",
        upstream_vendor="fixture",
        context_window=262144,
        max_output_tokens=4000,
    )
    fits = native_context_budget(route)

    def request_body(receipt):
        return json.dumps(
            {
                "model": "fixture-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "Synthetic classroom receipt" + ("x" * 197716),
                            }
                        ],
                    },
                    {
                        "type": "function_call",
                        "name": "task_evidence",
                        "arguments": "{}",
                        "call_id": "receipt_call",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "receipt_call",
                        "output": json.dumps(receipt, ensure_ascii=False),
                    },
                ],
                "max_output_tokens": 4000,
            },
            ensure_ascii=False,
        )

    assert not fits(request_body(batch))
    setup = SimpleNamespace(store=store, bridge=bridge, run=parent, grant=grant)
    with _mcp_client(setup) as (client, headers):
        model_receipt = _tool_call(
            client, headers, 1, "task_evidence", call_id="reader-batch"
        )["structuredContent"]
    assert model_receipt["status"] == "completed" and model_receipt["verified"]
    raw_data = batch["tool_calls"][0]["output"]["data"]
    public_data = model_receipt["tool_calls"][0]["output"]["data"]
    assert public_data["assignment_outputs"] == raw_data["assignment_outputs"]
    assert "node_outputs" not in public_data
    assert model_receipt["original_artifact_refs"] == [
        reference
        for source in batch["result_manifest"]["sources"]
        for reference in source["artifacts"]
    ]
    from app.infrastructure.xiaox.tools import _assignment_model_view

    for change in (
        {"verified": False},
        {"contract_checked": 1},
        {"result_manifest": {"complete": 1}},
        {"result_manifest": {"complete": True, "sources": None}},
        {"result_manifest": {"complete": True, "sources": [{"artifacts": False}]}},
        {"status": "failed", "success": False},
        {"reconciliation_required": True},
        {"pending_approval": True},
    ):
        failure = {**batch, **change}
        assert _assignment_model_view(failure) is failure
    frozen = store.get(parent.run_id).metadata["calls"]["reader-batch"]["receipt"]
    assert frozen["tool_calls"][0]["output"]["data"]["node_outputs"] == raw_data["node_outputs"]
    assert (
        frozen["tool_calls"][0]["output"]["data"]["assignment_outputs"]
        == raw_data["assignment_outputs"]
    )
    assert fits(request_body(model_receipt)), len(request_body(model_receipt).encode())
    assert (
        len(json.dumps(model_receipt, ensure_ascii=False).encode())
        < len(json.dumps(batch, ensure_ascii=False).encode()) // 2
    )
    print(
        "MODEL_RECEIPT_BYTES",
        len(json.dumps(batch, ensure_ascii=False).encode()),
        len(json.dumps(model_receipt, ensure_ascii=False).encode()),
    )
    root = store.get(parent.run_id).run
    facts = classification_metadata(root)
    result = base_runtime_result(parent.run_id)
    # A synthetic final model message tests the existing terminal projector,
    # without invoking a model or fabricating business receipts.
    result["output"] = "北表首0末999、1000行；南表首0末1998、1000行。两份原文件未改。"
    facts["goal_verification"] = completion_receipt(facts, rows, result["output"])
    assert classify_runtime_result(result, rows, facts, "auto", "completed") == "completed", (
        result.get("error")
    )
    assert result.get("ok") is True
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.domain.task_lifecycle.runtime_receipts import released_runtime_artifacts
    from app.fastapi_routes.domains.agent.artifact_routes import router as artifact_router
    from app.infrastructure.xiaox.receipts import released_descendant_artifacts

    assert released_runtime_artifacts(result) == []  # direct outer has no files
    files = released_descendant_artifacts(root, repo.get)
    assert len(files) == 2, files
    assert all(f["run_id"] == assigned.run_id for f in files)
    expected = {(a["artifact_id"], a["metadata"]["sha256"])
                for call in assigned.tool_calls for a in call.output["artifacts"]}
    assert {(f["artifact_id"], f["metadata"]["sha256"]) for f in files} == expected
    payload = runtime_chat_payload({**result, "output_artifacts": files}, conversation_id=session)
    assert payload["data"]["output_artifacts"] == files

    # Actual original HTTP download handler uses the real scoped principal;
    # the reader bytes and hash are not taken from the model-written reply.
    artifact_app = FastAPI()
    artifact_app.include_router(artifact_router)
    with TestClient(artifact_app, headers=actor.headers) as client:
        for file in files:
            response = client.get(file["uri"])
            assert response.status_code == 200
            assert hashlib.sha256(response.content).hexdigest() == file["metadata"]["sha256"]
    stranger = trusted_actor(role="isolated-reader-stranger", permissions=["employee.execute"])
    with TestClient(artifact_app, headers=stranger.headers) as client:
        assert all(client.get(f["uri"]).status_code != 200 for f in files)
    for attribute, invalid in (("user_id", "999999"), ("status", "failed")):
        damaged = deepcopy(assigned)
        setattr(damaged, attribute, invalid)
        assert released_descendant_artifacts(root, lambda rid: damaged if rid == assigned.run_id else repo.get(rid)) == []

    stale = deepcopy(root)
    for call in stale.metadata["xiaox_runtime"]["calls"].values():
        manifest = (call.get("receipt") or {}).get("result_manifest") or {}
        for source in manifest.get("sources") or []:
            for reference in source.get("artifacts") or []:
                reference["uri"] = "https://example.invalid/forged.json"
        if manifest:
            manifest["digest"] = canonical_digest({key: value for key, value in manifest.items() if key != "digest"})
    assert released_descendant_artifacts(stale, repo.get) == []
    assert outer_call.metadata["verification"]["accepted"]
    checks = [
        c for c in outer_call.metadata["verification"]["checks"] if c["source"] == "run_artifact"
    ]
    assert len(checks) == 2
    assert {c["evidence"]["run_id"] for c in checks} == {assigned.run_id}
    assert {c["evidence"]["artifact_id"] for c in checks} == {
        c.output["artifacts"][0]["artifact_id"] for c in assigned.tool_calls
    }

    from app.application.agent_orchestrator.artifact_files import (
        artifact_path,
        verified_delivery_artifacts,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.employee_runtime.orchestrator import verify_assignment_completion

    delivered = verified_delivery_artifacts([], {child.run_id: child, assigned.run_id: assigned})
    assert {(item["run_id"], item["artifact_id"]) for item in delivered} == {
        (assigned.run_id, call.output["artifacts"][0]["artifact_id"])
        for call in assigned.tool_calls
    }
    outer_step = child.steps[0]
    outer_context = {
        **child.metadata["runtime_context"],
        **task_execution_context(child, outer_step),
        "run_id": child.run_id,
        "step_id": outer_step.step_id,
        "node_id": outer_step.node_id,
    }

    def original_report():
        return verify_assignment_completion(child, outer_step, outer_call, outer_context)

    assert original_report()["status"] == "verified"
    original_get = repo.get
    for attribute, invalid in (("user_id", "999999"), ("status", "failed")):
        damaged = deepcopy(assigned)
        setattr(damaged, attribute, invalid)
        with monkeypatch.context() as patch:
            patch.setattr(
                repo,
                "get",
                lambda run_id: damaged if run_id == assigned.run_id else original_get(run_id),
            )
            report = original_report()
            assert report["status"] != "verified"
            assert not any(c["source"] == "run_artifact" for c in report["checks"])
    path = artifact_path(
        assigned.run_id, assigned.tool_calls[0].output["artifacts"][0]["artifact_id"]
    )
    original_bytes = path.read_bytes()
    try:
        path.write_bytes(b"tampered synthetic artifact")
        report = original_report()
        assert report["status"] != "verified"
        assert not any(c["source"] == "run_artifact" for c in report["checks"])
    finally:
        path.write_bytes(original_bytes)
    assert original_report()["status"] == "verified"
