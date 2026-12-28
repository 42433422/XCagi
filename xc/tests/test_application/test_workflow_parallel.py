"""Workflow read concurrency, authenticated scope and serial writes."""

from __future__ import annotations

import threading
import time

import pytest

from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.infrastructure.tenant_scope import current_tenant_id, tenant_scope
from app.infrastructure.workflow.langgraph_runtime import XCAGILangGraphRuntime as WorkflowEngine


def _engine_with_dispatch(dispatch):
    return WorkflowEngine(tool_dispatcher=dispatch)


def _plan(nodes):
    return PlanGraph(
        plan_id="p1",
        intent="parallel_test",
        todo_steps=["t"],
        nodes=nodes,
        risk_level="low",
    )


def _read_node(node_id: str, marker: str = "", **kw) -> WorkflowNode:
    return WorkflowNode(
        node_id=node_id,
        tool_id="products",
        action="query",
        params={"marker": marker},
        risk="low",
        idempotent=True,
        **kw,
    )


def _artifact_write(node_id, output):
    return WorkflowNode(
        node_id=node_id,
        tool_id="excel_analyzer",
        action="analyze",
        params={"file_path": "input.xlsx", "output_json": output},
        risk="low",
        idempotent=True,
    )


class _ConcurrentCalls:
    """A fresh counter per workflow. Wait outside the lock so calls can overlap."""

    def __init__(self, wait, *, return_tool=False):
        self.wait = wait
        self.return_tool = return_tool
        self.lock = threading.Lock()
        self.active = self.peak = 0

    def __call__(self, tool_id, action, params):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            self.wait()
        finally:
            with self.lock:
                self.active -= 1
        return {"success": True, "data": [tool_id]} if self.return_tool else {"success": True}


class TestWorkflowParallel:
    def test_read_only_nodes_run_concurrently(self):
        rendezvous = threading.Barrier(3, timeout=3)
        dispatch = _ConcurrentCalls(rendezvous.wait, return_tool=True)

        engine = _engine_with_dispatch(dispatch)
        plan = _plan([_read_node("n1"), _read_node("n2"), _read_node("n3")])

        result = engine.run(plan)
        max_active = dispatch.peak
        assert result.success is True
        assert len(result.node_results) == 3
        assert max_active >= 3

    def test_write_nodes_run_serially(self):
        dispatch = _ConcurrentCalls(lambda: time.sleep(0.05))

        engine = _engine_with_dispatch(dispatch)
        nodes = [
            WorkflowNode(
                node_id=node_id,
                tool_id="business_db",
                action="write",
                params={},
                risk="high",
                idempotent=False,
            )
            for node_id in ("w1", "w2")
        ]
        result = engine.run(_plan(nodes))
        max_active = dispatch.peak
        assert result.success is True
        assert max_active == 1

    @pytest.mark.parametrize("tenant_id", [None, 41, 42])
    def test_parallel_results_merged_into_node_outputs(self, tenant_id):
        def dispatch(tool_id, action, params):
            return {"success": True, "data": params.get("marker"), "tenant": current_tenant_id()}

        engine = _engine_with_dispatch(dispatch)
        nodes = [
            _read_node("n1", marker="a"),
            _read_node("n2", marker="b"),
            _read_node("n3", marker="c"),
        ]
        with tenant_scope(tenant_id):
            result = engine.run(_plan(nodes))

        outputs = result.final_context["node_outputs"]
        assert outputs["n1"]["data"] == "a"
        assert outputs["n2"]["data"] == "b"
        assert outputs["n3"]["data"] == "c"
        assert {output["tenant"] for output in outputs.values()} == {tenant_id}
        assert len(result.final_context["workflow_trace"]) == 3

    def test_parallel_false_falls_back_to_serial(self):
        dispatch = _ConcurrentCalls(lambda: time.sleep(0.02), return_tool=True)

        engine = _engine_with_dispatch(dispatch)
        plan = _plan([_read_node("n1"), _read_node("n2")])
        result = engine.run(plan, parallel=False)
        max_active = dispatch.peak
        assert result.success is True
        assert max_active == 1
        assert "n1" in result.final_context["node_outputs"]
        assert "n2" in result.final_context["node_outputs"]


@pytest.mark.parametrize("tool,action", [("products", "delete"), ("unknown_tool", "query")])
def test_model_read_flags_cannot_grant_parallel_mutation(tool, action):
    from app.infrastructure.workflow.langgraph_runtime import _ReadersWriterGate

    forged = WorkflowNode(
        node_id="forged", tool_id=tool, action=action, risk="low", idempotent=True
    )
    assert _ReadersWriterGate.is_reader(forged) is False
    assert _ReadersWriterGate.is_reader(_read_node("legitimate")) is True


@pytest.mark.parametrize("parallel", [False, True])
def test_failed_employee_read_only_blocks_its_dependency_branch(parallel):
    calls = []
    nodes = [
        WorkflowNode(
            node_id=node_id,
            tool_id="employee",
            action="context",
            params={"employee_id": node_id, "task": "review"},
            risk="low",
            idempotent=True,
            depends_on=deps,
        )
        for node_id, deps in (
            ("failed", []),
            ("dependent", ["failed"]),
            ("descendant", ["dependent"]),
            ("independent", []),
            ("independent_child", ["independent"]),
        )
    ]

    def dispatch(_tool, _action, params):
        node_id = params["employee_id"]
        calls.append(node_id)
        return {"success": node_id != "failed", "employee_id": node_id}

    result = WorkflowEngine(dispatch).run(_plan(nodes), parallel=parallel)
    assert result.success is False
    assert set(calls) == {"failed", "independent", "independent_child"}
    assert set(result.final_context["blocked"]) == {"dependent", "descendant"}
    status = result.final_context["workflow_status"]
    assert status["partial_completion"] is True
    assert status["completed_nodes"] == ["independent", "independent_child"]
    assert status["failed_nodes"] == ["failed"]
    assert status["remaining_nodes"] == ["dependent", "descendant", "failed"]


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("write_boundary", ["batch", "dependency", "route", "completed"])
def test_local_read_failure_preserves_the_write_batch_boundary(parallel, write_boundary):
    from app.application.workflow.checkpointer import WorkflowCheckpointer

    failed = _read_node("failed", "failed")
    independent = _read_node("independent", "independent")
    write = _artifact_write("write", "result.json")
    nodes = [failed, write, independent]
    if write_boundary == "dependency":
        write.depends_on = [failed.node_id]
    elif write_boundary == "route":
        failed.next = write.node_id
    elif write_boundary == "completed":
        nodes = [write, failed, independent]
    calls, checkpoint = [], WorkflowCheckpointer()

    def dispatch(tool, _action, params):
        node_id = "write" if tool == "excel_analyzer" else params["marker"]
        calls.append(node_id)
        return {"success": node_id != "failed", "result": node_id}

    plan = _plan(nodes)
    result = WorkflowEngine(dispatch).run(
        plan, parallel=parallel, checkpointer=checkpoint, max_retries=0
    )
    expected = ["failed"] if write_boundary == "batch" else ["failed", "independent"]
    if write_boundary == "completed":
        expected.insert(0, "write")
    assert result.success is False and calls == expected
    assert set(result.final_context["blocked"]) == {item.node_id for item in nodes} - set(expected)
    completed = set(expected) - {"failed"}
    if completed:
        assert set(checkpoint.latest_checkpoint(plan.plan_id)["executed_nodes"]) == completed
        assert result.final_context["workflow_status"]["partial_completion"] is True
    else:
        assert checkpoint.list_checkpoints(plan.plan_id) == []
    if write_boundary == "completed":
        assert result.final_context["node_outputs"]["write"] == {"success": True, "result": "write"}


@pytest.mark.parametrize("risk,idempotent", [("high", True), ("low", False)])
def test_stricter_read_node_policy_keeps_failure_global(risk, idempotent):
    failed = _read_node("failed", "failed")
    failed.risk, failed.idempotent = risk, idempotent
    calls = []

    def dispatch(_tool, _action, params):
        calls.append(params["marker"])
        return {"success": params["marker"] != "failed"}

    result = WorkflowEngine(dispatch).run(
        _plan([failed, _read_node("independent", "independent")]), max_retries=0
    )
    assert result.success is False and calls == ["failed"]
    assert result.final_context["failure"]["halt"] is True


@pytest.mark.parametrize(
    "failure",
    [
        {"success": False, "outcome": "unknown", "reconciliation_required": True},
        {"success": True, "requires_approval": True},
        {"success": False, "execution_state": "paused"},
        {"success": False, "execution_state": "cancelled"},
        {"success": False, "error_code": "tool_permission_denied", "retryable": False},
        {"success": False, "error_code": "budget_exceeded"},
        {"success": False, "error_code": "result_verification_required"},
        pytest.param(
            {"success": True, "verification": {"accepted": False, "status": "unverified"}},
            id="verification_fence",
        ),
        pytest.param(
            {
                "success": True,
                "artifact_postcondition": {"accepted": False, "status": "inconclusive"},
            },
            id="artifact_verification_fence",
        ),
        {"success": False, "error_code": "unknown_failure_class"},
        {"success": False, "error_code": {"code": "tool_timeout"}},
        {"success": False, "error_code": []},
        {"success": False, "error_code": 0},
    ],
)
def test_control_and_unsettled_failures_do_not_release_independent_work(failure):
    calls = []

    def dispatch(_tool, _action, params):
        calls.append(params["marker"])
        return failure if params["marker"] == "failed" else {"success": True}

    result = WorkflowEngine(dispatch).run(
        _plan([_read_node("failed", "failed"), _read_node("independent", "independent")]),
        parallel=False,
    )
    assert result.success is False
    assert calls == ["failed"]


def test_low_risk_idempotent_artifact_writes_are_exclusive():
    dispatch = _ConcurrentCalls(lambda: time.sleep(0.03))
    nodes = [_artifact_write(node_id, "same-output.json") for node_id in ("one", "two")]
    assert WorkflowEngine(dispatch).run(_plan(nodes)).success is True
    maximum = dispatch.peak
    assert maximum == 1


def test_independent_signed_employee_assignments_run_concurrently(monkeypatch):
    from app.application.employee_runtime.orchestrator import EmployeeOrchestrator
    from app.domain.workbook_write_contract import WORKBOOK_READER
    from app.infrastructure.workflow.langgraph_runtime import _ReadersWriterGate

    monkeypatch.setenv("XCAGI_PLAN_PARALLEL_MAX", "2")
    assignments = [
        {
            "task_id": file,
            "employee_id": WORKBOOK_READER,
            "objective": f"核对{file}",
            "input": {"upload_id": file},
        }
        for file in ("north", "south")
    ]
    plan = EmployeeOrchestrator._assignment_plan(
        "lead", "核对两份文件", assignments, {"run_id": "original"}
    )
    barrier = threading.Barrier(2, timeout=5)

    def dispatch(tool_id, action, params):
        assert (tool_id, action) == ("employee", "execute")
        barrier.wait()
        return {"success": True, "source": params["input"]["upload_id"]}

    result = _engine_with_dispatch(dispatch).run(plan)
    assert result.success
    outputs = result.final_context["node_outputs"]
    assert {out["source"] for out in outputs.values()} == {"north", "south"}
    first, second = plan.nodes
    first.risk = "high"
    second.params["employee_id"] = "untrusted"
    assert not _ReadersWriterGate.is_reader(first)
    assert not _ReadersWriterGate.is_reader(second)


@pytest.mark.parametrize("failed_read", [True, False])
def test_workflow_gate_releases_failed_call_without_losing_tenant(failed_read):
    from app.infrastructure.workflow.langgraph_runtime import _ReadersWriterGate

    gate = _ReadersWriterGate(parallel=True, max_readers=1)
    reader, writer = _read_node("read"), _artifact_write("write", "result.json")

    def fail(node):
        assert current_tenant_id() == 41
        raise ValueError(node.node_id)

    done = threading.Event()
    with tenant_scope(41), pytest.raises(ValueError, match="read" if failed_read else "write"):
        gate.execute(reader if failed_read else writer, fail)
    worker = threading.Thread(target=gate.execute, args=(writer, lambda _: done.set()), daemon=True)
    worker.start()
    worker.join(timeout=3)
    assert done.is_set() and not worker.is_alive()


@pytest.mark.parametrize("unknown", [True, False])
def test_deferred_admission_never_overrides_uncertain_effects(unknown):
    calls = []

    def dispatch(*args):
        calls.append(args)
        return {
            "success": False, "error_code": "tool_rate_limited", "retryable": True,
            "retry_after": 7, "requires_reconciliation": unknown,
        }

    run = _engine_with_dispatch(dispatch).run(_plan([_read_node("read")]), max_retries=7)
    result = run.node_results[0]
    assert len(calls) == 1 and not result.success and result.retries == 0
    assert result.retryable is not unknown
    assert ("尚未执行" in result.recovery_hint) is not unknown
    if not unknown:
        assert "7 秒" in result.recovery_hint
