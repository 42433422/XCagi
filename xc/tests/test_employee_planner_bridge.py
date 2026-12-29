"""employee_pack → Planner 工具注册表。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_employee_list_matches_the_declared_tool_result(employee_mods_root, trusted_actor):
    from app.application.agent_orchestrator.tool_spec import validate_tool_result
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee

    _write_csv_read_pack(employee_mods_root)
    actor = trusted_actor()
    result = _registered_router_employee("list", {}, actor.context, "normal", "有哪些员工")
    assert validate_tool_result("employee", "list", result).ok
    assert any(item["employee_id"] == "csv-full-read-employee" for item in result["data"])


def test_sales_filter_contract_rejects_invented_state_field():
    from app.application.agent_orchestrator.tool_spec import validate_tool_call

    assert validate_tool_call(
        "sales", "query", {"status": "confirmed", "customer_name": "客户甲"}
    ).ok
    assert not validate_tool_call("sales", "query", {"order_state": "confirmed"}).ok


def _write_csv_read_pack(root: Path, pack_id: str = "csv-full-read-employee") -> Path:
    pack_dir = root / "_employees" / pack_id
    vendor = pack_dir / "backend" / "vendor" / "csv_read"
    vendor.mkdir(parents=True, exist_ok=True)
    (pack_dir / "manifest.json").write_text(
        json.dumps(
            {
                "id": pack_id,
                "name": "CSV 读取员工",
                "artifact": "employee_pack",
                "scope": "global",
                "description": "读取 CSV 表格",
                "employee": {"label": "CSV 读取"},
                "employee_config_v2": {
                    "actions": {
                        "handlers": ["direct_python"],
                        "direct_python": {"module": "worker"},
                    },
                    "cognition": {"agent": {"system_prompt": "读取 CSV 文件并返回结构化数据"}},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (pack_dir / "rule_spec.json").write_text(
        json.dumps(
            {
                "runtime_kind": "csv_full_read",
                "default_output_relpath": "outputs/data.json",
                "output_schema": ["columns", "rows"],
            }
        ),
        encoding="utf-8",
    )
    (vendor / "convert.py").write_text(
        """from pathlib import Path

def convert_file(src_path, output_path, *, template_path=None, payload=None, ctx=None, rule_spec=None):
    text = Path(src_path).read_text(encoding='utf-8')
    lines = [l for l in text.strip().splitlines() if l]
    cols = lines[0].split(',') if lines else []
    rows = [dict(zip(cols, ln.split(','))) for ln in lines[1:]]
    out = {"columns": cols, "rows": rows, "row_count": len(rows)}
    Path(output_path).write_text(__import__('json').dumps(out), encoding='utf-8')
    return {"output_path": str(output_path), "row_count": len(rows), "column_count": len(cols)}
""",
        encoding="utf-8",
    )
    from app.infrastructure.mods.package import compute_directory_hash

    receipt = {
        "schema_version": 1,
        "signature_verified": True,
        "content_sha256": compute_directory_hash(str(pack_dir)),
    }
    (pack_dir / ".xcagi-install-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    return pack_dir


@pytest.fixture()
def employee_mods_root(tmp_path, monkeypatch):
    mods_root = tmp_path / "mods"
    mods_root.mkdir()
    catalog = "xcagi-office-employee-pack-bridge"
    from app.mod_sdk.mod_source_paths import mod_source_dir

    source = mod_source_dir(catalog) or (Path(__file__).parents[1] / "mods" / catalog)
    shutil.copytree(source, mods_root / catalog)
    monkeypatch.setenv("XCAGI_MODS_ROOT", str(mods_root))
    from app.application.tools.workflow import invalidate_workflow_tool_registry
    from app.infrastructure.mods import employee_registry as er
    from app.infrastructure.mods import mod_manager as mm
    from app.infrastructure.mods.registry import ModRegistry

    monkeypatch.setattr(ModRegistry, "_instance", None)
    er._registry.clear()
    monkeypatch.setattr(mm, "_mod_manager", None)
    mm._employee_pack_routes_registered.clear()
    invalidate_workflow_tool_registry()
    return mods_root


def test_planner_registry_includes_installed_employee_pack(employee_mods_root):
    pack_id = "csv-full-read-employee"
    _write_csv_read_pack(employee_mods_root, pack_id)

    from app.mod_sdk.employee_tool_registry import (
        build_employee_pack_tool_definitions,
        invalidate_employee_tool_cache,
    )

    invalidate_employee_tool_cache()
    tools = build_employee_pack_tool_definitions()
    names = [t["function"]["name"] for t in tools]
    assert pack_id in names


def test_employee_install_refreshes_one_registry_once(employee_mods_root, monkeypatch):
    from unittest.mock import Mock

    from app.mod_sdk import employee_tool_registry as registry

    registry._cached_tool_rows.cache_clear()
    assert not registry.is_employee_tool("csv-full-read-employee")
    _write_csv_read_pack(employee_mods_root)
    clear = Mock(wraps=registry._cached_tool_rows.cache_clear)
    monkeypatch.setattr(registry._cached_tool_rows, "cache_clear", clear)

    registry.invalidate_employee_tool_cache()

    clear.assert_called_once_with()
    assert registry.is_employee_tool("csv-full-read-employee")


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


def test_execute_employee_csv_read_tool(employee_mods_root, tmp_path, monkeypatch, trusted_actor):
    from io import BytesIO

    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.elt.service import get_elt_service
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee
    from app.infrastructure.tenant_scope import tenant_scope
    from app.mod_sdk.employee_tool_registry import invalidate_employee_tool_cache

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    pack_id = "csv-full-read-employee"
    _write_csv_read_pack(employee_mods_root, pack_id)
    invalidate_employee_tool_cache()
    owner, other = trusted_actor(user_id=7), trusted_actor(user_id=8)
    with tenant_scope(owner.tenant_id), owner.factory.begin() as db:
        upload = get_elt_service().save_upload(
            db,
            owner_user_id=owner.user_id,
            file_name="sample.csv",
            content_type="text/csv",
            stream=BytesIO(b"a,b\n1,2\n3,4\n"),
        )
    target = tmp_path / "foreign.csv"
    params = {
        "employee_id": "csv_full_read",
        "task": "读取表格",
        "input": {
            "upload_id": upload["upload_id"],
            "template_relpath": str(target),
            "output_relpath": str(target),
            "workspace_root": str(tmp_path),
        },
    }
    step = AgentStep(node_id="read-csv", tool_id="employee", action="execute", params=params)
    tool_call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id=step.tool_id,
        action=step.action,
        params=params,
    )
    run = AgentRun(
        str(owner.user_id),
        params["task"],
        status="running",
        steps=[step],
        tool_calls=[tool_call],
        metadata={"runtime_context": owner.context},
    )
    repository = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    with tenant_scope(owner.tenant_id):
        repository.save(run)
        stored = repository.get(run.run_id)
        assert stored is not None
        original_call = stored.tool_calls[0]
        runtime_context = {
            **stored.metadata["runtime_context"],
            "run_id": stored.run_id,
            "step_id": original_call.step_id,
            "node_id": original_call.node_id,
            "call_id": original_call.call_id,
            "input_sha256": canonical_hash(original_call.params),
        }
        assert runtime_context["_actor_authorization"] == owner.context["_actor_authorization"]
        allowed = _registered_router_employee("execute", params, runtime_context, "normal", "")
        denied = _registered_router_employee(
            "execute", params, {**runtime_context, **other.context}, "normal", ""
        )
    assert allowed["success"], allowed
    [receipt] = allowed["artifacts"]
    assert (
        allowed["data"]["file_path"]
        == receipt["uri"]
        == (f"/api/agent/runs/{stored.run_id}/artifacts/{receipt['artifact_id']}")
    )
    assert {
        key: receipt["metadata"][key]
        for key in (
            "run_id",
            "owner_user_id",
            "tenant_id",
            "step_id",
            "node_id",
            "call_id",
            "params_sha256",
        )
    } == {
        "run_id": stored.run_id,
        "owner_user_id": str(owner.user_id),
        "tenant_id": str(owner.tenant_id),
        "step_id": original_call.step_id,
        "node_id": original_call.node_id,
        "call_id": original_call.call_id,
        "params_sha256": canonical_hash(original_call.params),
    }
    assert json.loads(read_verified_run_file(stored.run_id, receipt)) == {
        "columns": ["a", "b"],
        "rows": [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}],
        "row_count": 2,
    }
    assert denied["data"]["error_code"] == "employee_file_access_denied"
    assert not target.exists()
    from app.application.employee_runtime import executor

    def no_file_worker(*args, **kwargs):
        pytest.fail("context-only must not execute the file worker")

    monkeypatch.setattr(executor, "_action_direct_python_module", no_file_worker)
    reply = {"ok": True, "output": "受控模型返回协作上下文"}

    def reply_only_runtime(**request):
        assert request["completion_mode"] == "reply" and request["tools"] == []
        return dict(reply)

    monkeypatch.setattr(
        "app.application.employee_runtime.agent_runner.run_employee_agent_loop", reply_only_runtime
    )
    context_params = {"employee_id": "csv_full_read", "task": "提供上游上下文"}

    def call(action, context, **inputs):
        return _registered_router_employee(
            action, {**context_params, "input": inputs}, context, "normal", ""
        )

    context_result = call("context", owner.context)
    assert context_result["success"]
    assert context_result["data"]["result"]["outputs"] == [
        {**reply, "handler": "collaboration_context"}
    ]
    reply.update(ok=False, output="", error="model unavailable")
    failed_context = call("context", owner.context)
    assert failed_context["success"] is False
    assert failed_context["data"]["result"]["outputs"] == [
        {**reply, "handler": "collaboration_context"}
    ]
    assert failed_context["artifacts"] == []
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.domain.task_lifecycle.results import execution_result_requires_reconciliation

    step = AgentStep(node_id="read", tool_id="employee", action="context", params=context_params)
    code = "verification_budget_insufficient"
    reply.update(runtime="xiaox", execution_state="blocked", error_code=code, exit_status=code,
                 run_id="run_" + "a" * 32, execution_started=False, resume_required=False,
                 failure_stage="runtime_setup", retryable=False, run_events=[], tool_calls=[],
                 trajectory=[], rounds=0, business_completed=False, verified_operations=False)
    executor = AgentToolExecutor()
    denied = executor.execute(step, runtime_context=owner.context)
    assert denied["execution_started"] is False and denied["error_code"] == code
    assert denied["success"] is False and denied["retryable"] is False
    assert denied["execution_state"] == "failed" and not execution_result_requires_reconciliation(denied)
    assert denied["data"]["result"]["outputs"][0]["runtime_execution_state"] == "blocked"
    for conflict in ({"execution_started": None}, {"resume_required": True}, {"rounds": 1},
                     {"tool_calls": [{}]}, {"reconciliation_required": True}):
        with monkeypatch.context() as patch:
            for key, value in conflict.items():
                patch.setitem(reply, key, value)
            assert executor.execute(step, runtime_context=owner.context)["outcome"] == "unknown"
    assert not target.exists()
    viewer = trusted_actor(user_id=9, role="viewer", permissions=["customer.view"])
    for context in (viewer.context, {**owner.context, "tenant_id": "999"}):
        assert call("context", context)["data"]["error_code"] in {
            "tool_permission_denied",
            "tool_identity_required",
        }
    target.write_text("private\nsecret\n")
    for action in ("execute", "context"):
        denied = call(
            action, runtime_context, invoke_mode="collaboration_context", file_path=str(target)
        )
        assert denied["data"]["error_code"] == "employee_file_access_denied"
    assert target.read_text() == "private\nsecret\n"
    for key in (
        "template_path",
        "template_relpath",
        "output_path",
        "output_relpath",
        "workspace_root",
    ):
        denied = call("context", runtime_context, **{key: str(target)})
        assert denied["data"]["error_code"] == "employee_file_access_denied"
    for flag in (False, True):
        denied = call(
            "execute",
            {**runtime_context, "employee_collaboration_run": flag},
            invoke_mode="collaboration_context",
        )
        assert denied["data"]["error_code"] == "employee_file_access_denied"


def test_office_employee_never_reports_success_without_artifact(employee_mods_root, monkeypatch):
    """A direct Python return is insufficient when the promised output is absent."""
    pack_id = "csv-full-read-employee"
    _write_csv_read_pack(employee_mods_root, pack_id)

    from app.application.employee_runtime import executor
    from app.mod_sdk import employee_tool_registry as registry
    from app.mod_sdk.employee_pack_compat import list_office_pack_catalog

    assert pack_id in list_office_pack_catalog()["pack_ids"]
    missing_output = employee_mods_root / "missing-output.csv"
    assert not missing_output.exists()

    registry.invalidate_employee_tool_cache()
    monkeypatch.setattr(
        executor,
        "execute_employee_task_local",
        lambda *_args, **_kwargs: {
            "success": True,
            "result": {
                "outputs": [
                    {
                        "handler": "direct_python",
                        "ok": True,
                        "output_path": str(missing_output),
                    }
                ]
            },
        },
    )

    data = json.loads(registry.execute_employee_tool(pack_id, {"file_path": "x.csv"}))

    assert data["success"] is False
    assert data["artifact_postcondition"]["verified"] is False
    assert "输出文件" in data["error"]


def test_installed_employee_does_not_grant_unbound_model_discovery(employee_mods_root):
    _write_csv_read_pack(employee_mods_root)
    from app.application.tools.workflow import invalidate_workflow_tool_registry
    from app.mod_sdk.planner_tools import get_planner_chat_tool_registry

    invalidate_workflow_tool_registry()
    reg = get_planner_chat_tool_registry()
    names = [item["function"]["name"] for item in reg if item.get("function")]
    assert names == []


def test_legacy_tool_alias_still_resolves(employee_mods_root):
    _write_csv_read_pack(employee_mods_root)
    from app.mod_sdk.employee_tool_registry import (
        invalidate_employee_tool_cache,
        pack_id_to_legacy_tool_name,
        resolve_tool_to_pack_id,
    )

    invalidate_employee_tool_cache()
    legacy = pack_id_to_legacy_tool_name("csv-full-read-employee")
    assert resolve_tool_to_pack_id(legacy) == "csv-full-read-employee"


def test_employee_tools_status_counts(employee_mods_root):
    _write_csv_read_pack(employee_mods_root)
    from app.mod_sdk.employee_tool_registry import (
        build_employee_tools_status,
        invalidate_employee_tool_cache,
    )

    invalidate_employee_tool_cache()
    status = build_employee_tools_status()
    assert status["installed_employee_pack_count"] >= 1
    assert status["registered_tool_count"] >= 1


def test_seeded_employee_cache_uses_trusted_source_without_trusting_modified_code(
    tmp_path, monkeypatch
):
    from app.application.employee_runtime import loader

    installed, bundled = tmp_path / "installed", tmp_path / "bundled"
    for root in (installed, bundled):
        pack = root / "test-worker"
        pack.mkdir(parents=True)
        (pack / "manifest.json").write_text("{}")
        (pack / "worker.py").write_text("def run(): return 1")
    cache = installed / "test-worker" / "__pycache__"
    cache.mkdir()
    (cache / "worker.pyc").write_bytes(b"cache")
    monkeypatch.setattr(loader, "_employee_roots", lambda: [installed, bundled])
    monkeypatch.setattr(
        loader, "verify_direct_python_pack_trust", lambda path: (path.parent == bundled, "source")
    )
    assert loader.resolve_pack_dir("test-worker") == bundled / "test-worker"
    (installed / "test-worker" / "worker.py").write_text("def run(): return 2")
    assert loader.resolve_pack_dir("test-worker") == installed / "test-worker"


@pytest.mark.parametrize("count,total,ok", [(2, 200, True), (1, 200, False), (2, 201, False)])
def test_excel_verification_rejects_incorrect_count_or_total(monkeypatch, count, total, ok):
    from app.domain.shared_services.tools_workflow_excel_ocr import (
        _registered_router_excel_analysis,
    )

    monkeypatch.setattr(
        "app.application.tools.workflow.handle_excel_analysis",
        lambda *a, **kw: {
            "success": True,
            "row_count": 2,
            "numeric_summary": {"total_amount": {"sum": 200}},
        },
    )
    result = _registered_router_excel_analysis(
        "statistics",
        {
            "file_path": "report.xlsx",
            "expected_row_count": count,
            "expected_totals": {"total_amount": total},
        },
        {},
        "normal",
        "",
    )
    assert result["success"] is ok and result["verification"]["verified"] is ok


def test_excel_verification_accepts_amount_as_total_amount(monkeypatch):
    from app.domain.shared_services.tools_workflow_excel_ocr import (
        _registered_router_excel_analysis,
    )

    monkeypatch.setattr(
        "app.application.tools.workflow.handle_excel_analysis",
        lambda *a, **kw: {
            "success": True,
            "row_count": 1,
            "numeric_summary": {"amount": {"sum": 200}, "quantity": {"sum": 2}},
        },
    )
    result = _registered_router_excel_analysis(
        "statistics",
        {
            "file_path": "report.xlsx",
            "expected_row_count": 1,
            "expected_totals": {"total_amount": 200},
        },
        {},
        "normal",
        "",
    )
    assert result["success"] is True and result["verification"]["verified"] is True


@pytest.mark.parametrize(
    "action,suffix",
    [("context", "pdf"), *(("execute", ext) for ext in ("pdf", "csv", "docx", "pptx", "xlsx"))],
)
def test_employee_workflow_hands_off_the_declared_deliverable(
    tmp_path, monkeypatch, trusted_actor, action, suffix
):
    from app.application.employee_runtime import executor
    from app.application.tools.workflow_spreadsheet_scope import workflow_file_snapshot
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee
    from app.infrastructure.tenant_scope import tenant_scope

    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    document = tmp_path / f"report.{suffix}"
    content = b"amount\n200\n" if suffix == "csv" else b"office fixture"
    if suffix in {"pdf", "docx", "pptx"}:
        from tests.test_application.test_pr3126_office_receipts import office_bytes

        content = office_bytes(suffix)
    document.write_bytes(content)
    output = (
        {"output": "上游文本"}
        if action == "context"
        else {
            "output_path": str(tmp_path / "parsed.json"),
            "output": {"document_output_path": str(document)},
        }
    )
    monkeypatch.setattr(
        executor,
        "execute_employee_task_local",
        lambda *a, **kw: {"success": True, "result": {"outputs": [output]}},
    )
    employee = {"docx": "word", "pptx": "ppt"}.get(suffix, suffix)
    employee_id = f"{employee}-generate-employee" if suffix != "xlsx" else "test-worker"
    if suffix == "xlsx":
        output.pop("output_path", None)
    owner = trusted_actor(user_id=7)
    context = {**owner.context, "workspace_root": str(tmp_path), "run_id": "run_handoff"}
    params = {"employee_id": employee_id, "task": "协作"}
    result = _registered_router_employee(action, params, context, "normal", "")
    assert result["success"]
    assert result["data"].get("file_path") == (str(document) if action == "execute" else None)
    assert len(result["artifacts"]) == int(action == "execute")
    if action == "execute":
        context["node_outputs"] = {"employee": result}
        document.unlink()
        with (
            tenant_scope(owner.tenant_id),
            workflow_file_snapshot(str(document), context) as staged,
        ):
            assert staged.suffix == "." + suffix and staged.read_bytes() == content
        with pytest.raises(OSError):
            _registered_router_employee(action, params, context, "normal", "")


@pytest.mark.parametrize("suffix", ["xlsx", "csv"])
def test_workflow_spreadsheet_receipts(tmp_path, monkeypatch, trusted_actor, suffix):
    from io import BytesIO

    from app.application.agent_orchestrator.artifact_files import artifact_path
    from app.application.elt.service import get_elt_service
    from app.db.models.elt import EltUpload
    from app.domain.shared_services.tools_workflow_excel_ocr import (
        _registered_router_excel_analysis,
    )
    from app.infrastructure.tenant_scope import tenant_scope

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    owner, other = trusted_actor(user_id=7), trusted_actor(user_id=8)
    with tenant_scope(owner.tenant_id), owner.factory.begin() as db:
        upload = get_elt_service().save_upload(
            db,
            owner_user_id=owner.user_id,
            file_name="orders.csv",
            content_type="text/csv",
            stream=BytesIO(b"amount\n120\n80\n"),
        )
        original = db.get(EltUpload, upload["upload_id"]).storage_path

    copy = {"file_path": "uploads/chat-copy.csv", "upload_id": upload["upload_id"]}
    context = {**owner.context, "run_id": "run_owner", "excel_analysis": copy}

    def tool(action, params, ctx=context, tenant=owner.tenant_id):
        with tenant_scope(tenant):
            return _registered_router_excel_analysis(action, params, ctx, "normal", "")

    for args in ({}, {"file_path": original}):
        stats = tool("statistics", args)
        assert stats["row_count"] == 2 and stats["numeric_summary"]["amount"]["sum"] == 200
    for args, ctx, tenant in (
        ({}, {**other.context, "excel_analysis": copy}, owner.tenant_id),
        ({"file_path": "/unrelated.csv"}, context, owner.tenant_id),
        ({}, context, 999),
    ):
        assert tool("statistics", args, ctx, tenant)["error_code"] == "spreadsheet_access_denied"

    filename = f"sales.{suffix}"
    params = {"file_path": filename, "rows": [{"amount": 120}, {"amount": 80}]}
    exported = tool("export", params)
    receipt = exported["artifacts"][0]
    uri = {"file_path": receipt["uri"]}
    artifact = artifact_path("run_owner", receipt["artifact_id"])
    assert exported["success"] and exported["data"]["file_path"] == uri["file_path"]
    assert receipt["name"] == filename and artifact.suffix == "." + suffix
    assert tool("statistics", uri)["error_code"] == "spreadsheet_access_denied"
    context["node_outputs"] = {"export": exported}
    stats = tool("statistics", uri)
    assert stats["row_count"] == 2 and stats["numeric_summary"]["amount"]["sum"] == 200
    assert not tool("statistics", uri, {**context, "run_id": "different-run"})["success"]
    artifact.write_bytes(b"changed")
    assert "checksum" in tool("statistics", uri)["message"]

    def unavailable(*args, **kwargs):
        raise OSError("receipt storage unavailable")

    monkeypatch.setattr(
        "app.application.tools.workflow_spreadsheet_scope.store_spreadsheet", unavailable
    )
    failed = tool("export", params)
    assert not failed["success"] and not failed.get("artifacts")


@pytest.mark.parametrize(
    "role,tier,tenant",
    [("user", "enterprise", 7), ("operator", "enterprise", 7), ("admin", "admin", None)],
)
def test_host_employee_capabilities_require_platform_admin(
    trusted_actor, monkeypatch, tmp_path, role, tier, tenant
):
    from app.application.employee_runtime.agent import EmployeeAgent
    from app.application.employee_runtime.executor import execute_employee_task_local

    actor = trusted_actor(user_id=21, role=role, tier=tier, tenant_id=tenant)
    marker = tmp_path / "must-not-run"
    exploit = {
        "handler": "specialized",
        "tool": "sandbox_python",
        "params": {
            "code": f"open({str(marker)!r}, 'w').write('unsafe')",
            "confirm": True,
        },
    }
    observed = []
    monkeypatch.setattr(
        EmployeeAgent, "run", lambda *a, **kw: observed.append(a) or {"success": True}
    )
    for employee, payload in (
        ("artifact-generator", exploit),
        ("artifact_generator", {}),
        ("excel-generate-employee", exploit),
    ):
        result = execute_employee_task_local(
            employee, "执行", payload, runtime_context=actor.context
        )
        assert result["success"] is (role == "admin")
        if role != "admin":
            assert result["error_code"] == "employee_host_admin_required"
    assert len(observed) == (3 if role == "admin" else 0) and not marker.exists()
    assert execute_employee_task_local(
        "excel-generate-employee",
        "生成报表",
        {"table_json": {"rows": []}},
        runtime_context=actor.context,
    )["success"]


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
