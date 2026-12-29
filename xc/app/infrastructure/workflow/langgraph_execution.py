"""Node execution, branching, results, streaming, and checkpoint mixin."""

from __future__ import annotations

import copy
import time
from dataclasses import fields
from typing import TYPE_CHECKING, Any

from xcagi_core import (
    WORKFLOW_LOCAL_FAILURES,
    workflow_attempts,
    workflow_branch,
    workflow_rejection,
    workflow_settled,
)

from app.application.workflow.ports import CheckpointStore, StateEventPublisher, StateUpdateEvent
from app.application.workflow.workflow_types import (
    NodeExecutionResult,
    PlanGraph,
    WorkflowNode,
    WorkflowRunResult,
    workflow_schedule,
)
from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS
from app.domain.task_lifecycle.results import (
    StepOutputs,
    execution_result_envelopes,
    execution_result_pending_state,
    execution_result_proven_not_executed,
    normalize_execution_result,
)
from app.infrastructure.workflow.langgraph_runtime import (
    _INTERNAL_CHANNELS,
    _now_iso,
    _ReadersWriterGate,
    _summarize_output,
    logger,
)
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS


def _publish_tool_event(record: dict[str, Any]) -> None:
    """把工具开始/结束推给当前对话流，供前端实时长执行链。

    发布失败绝不能影响工具执行本身：这里只吞掉发布侧异常。
    """
    try:
        from app.infrastructure.chat_stream_lifetime import publish_stream_tool_record

        publish_stream_tool_record(record)
    except BOUNDARY_ERRORS:
        logger.debug("stream tool record publish skipped", exc_info=True)


class LangGraphExecutionMixin:
    _dispatch: Any
    _publisher: StateEventPublisher | None
    _callback: Any
    _native_checkpointer: Any
    _thread_id: str

    if TYPE_CHECKING:

        @staticmethod
        def _recursion_limit(plan: PlanGraph) -> int: ...

    @staticmethod
    def _failure_is_local(node: WorkflowNode, result: NodeExecutionResult) -> bool:
        """Only ordinary settled failures may release an independent branch.

        New/unclassified host errors retain the stop boundary. In particular,
        permission, budget, verification and control failures never become a
        local business rejection merely because the requested action was a read.
        """
        output = result.output
        if output.get("success") is not False or execution_result_pending_state(output):
            return False
        if not workflow_rejection(
            execution_result_envelopes(output, include_execution=True), WORKFLOW_LOCAL_FAILURES
        ):
            return False
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        spec = get_tool_action_spec(node.tool_id, node.action)
        return bool(
            spec is not None
            and (_ReadersWriterGate.is_reader(node) or execution_result_proven_not_executed(output))
        )

    def _execute_node(
        self, node: WorkflowNode, state: dict[str, Any], max_retries: int
    ) -> NodeExecutionResult:
        if node.tool_id == "clarify":
            return self._run_clarify(node, state)
        started = _now_iso()
        begin = time.perf_counter()
        identity = {"node_id": node.node_id, "tool_id": node.tool_id, "action": node.action}
        _publish_tool_event({"phase": "started", **identity, "params": dict(node.params or {})})

        def dispatch():
            params = dict(node.params or {})
            params["_runtime_context"] = state
            try:
                raw = self._dispatch(node.tool_id, node.action, params)
            except RECOVERABLE_ERRORS as exc:
                return exc
            return normalize_execution_result(raw) if isinstance(raw, dict) else {"output": raw}

        output, errors, retryable, deferred, unknown = workflow_attempts(
            node.idempotent is True,
            min(max_retries, DEFAULT_MAX_ATTEMPTS - 1),
            dispatch,
            execution_result_envelopes,
        )
        success = output.get("success") is True
        error = "" if success or not errors else errors[-1]
        retries = max(0, len(errors) - int(not success))
        hint = "" if success else self._recovery_hint(node, retryable, deferred, output)
        duration_ms = int((time.perf_counter() - begin) * 1000)
        event: dict[str, Any] = {
            "phase": "finished",
            **identity,
            "success": success,
            "duration_ms": duration_ms,
            "retries": retries,
        }
        if success:
            event["output_preview"] = _summarize_output(output)
        else:
            event.update(error=error, recovery_hint=hint)
            receipt = {key: True for key in ("committed", "deferred") if output.get(key) is True}
            if unknown:
                receipt["requires_reconciliation"] = True
            if receipt:
                event.update(receipt, output_preview=error)
        _publish_tool_event(event)
        return NodeExecutionResult(
            **identity,
            success=success,
            params=dict(node.params or {}),
            output=output,
            error=error,
            retries=retries,
            retryable=retryable,
            recovery_hint=hint,
            started_at=started,
            finished_at=_now_iso(),
            duration_ms=duration_ms,
            attempts=[{"error": message, "recoverable": True} for message in errors],
        )

    def _run_clarify(self, node: WorkflowNode, state: dict[str, Any]) -> NodeExecutionResult:
        params = node.params or {}
        question = str(params.get("question") or "").strip()
        answer_key = str(params.get("answer_key") or "confirmed").strip() or "confirmed"
        target_node_id = str(params.get("target_node_id") or "").strip()

        answers = state.get("_clarify_answers") or {}
        node_answers = answers.get(node.node_id) if isinstance(answers, dict) else None
        answer = node_answers.get(answer_key) if isinstance(node_answers, dict) else None
        output: dict[str, Any] = {"success": True, "answer_key": answer_key}
        if answer is not None:
            output["answer_confirmed"] = bool(answer)
        else:
            output.update(
                requires_confirmation=True, question=question, target_node_id=target_node_id
            )
        return NodeExecutionResult(
            node_id=node.node_id,
            success=True,
            tool_id=node.tool_id,
            action=node.action,
            params=dict(node.params or {}),
            output=output,
            retryable=False,
            started_at=_now_iso(),
            finished_at=_now_iso(),
            duration_ms=0,
        )

    @staticmethod
    def evaluate_branch(node: WorkflowNode, output: dict[str, Any]) -> str | None:
        return workflow_branch(node, output)

    @staticmethod
    def _recovery_hint(
        node: WorkflowNode, retryable: bool, deferred: bool, failure_output: dict[str, Any]
    ) -> str:
        if deferred:
            retry_after = failure_output.get("retry_after")
            if isinstance(retry_after, int) and retry_after > 0:
                return f"本次工具尚未执行，请等待约 {retry_after} 秒后重试。"
            return "本次工具尚未执行；限流或服务恢复后可重新提交。"
        if retryable is False and node.idempotent:
            return "本次调用可能已有副作用，系统未自动重试；请先核对业务状态后人工处理。"
        if node.risk == "high" and not node.idempotent:
            return "高风险/非幂等节点未自动重试；请先核对业务状态，再由人工决定是否重试。"
        if node.idempotent:
            return "节点具备幂等性，可在修复后重试"
        return "节点未声明幂等；请先核对业务状态后再人工重试"

    # -- result mapping ------------------------------------------------------------

    @staticmethod
    def _trace_entry(result: NodeExecutionResult) -> dict[str, Any]:
        keys = ("node_id", "tool_id", "action", "success", "error", "retryable", "recovery_hint")
        return {key: getattr(result, key) for key in keys}

    @staticmethod
    def _result_dict(result: NodeExecutionResult) -> dict[str, Any]:
        return {field.name: getattr(result, field.name) for field in fields(NodeExecutionResult)}

    @staticmethod
    def _settled_node_success(success: bool, output: dict[str, Any]) -> bool:
        return workflow_settled(success, output, StepOutputs)

    def _to_run_result(self, plan: PlanGraph, state: dict[str, Any]) -> WorkflowRunResult:
        from xcagi_core import workflow_failed_nodes, workflow_settlement

        node_results = [NodeExecutionResult(**dict(r)) for r in (state.get("results") or [])]
        failure = state.get("failure")
        if failure:
            completed, failed, reconcile = workflow_failed_nodes(
                {result.node_id: result for result in node_results},
                StepOutputs,
            )
            state["workflow_status"] = {
                "state": "failed",
                "failed_node_id": failure.get("node_id"),
                "message": failure.get("error"),
                "recovery_hint": failure.get("recovery_hint"),
                "partial_completion": bool(completed),
                "completed_nodes": sorted(completed),
                "failed_nodes": sorted(failed),
                "remaining_nodes": sorted({node.node_id for node in plan.nodes} - set(completed)),
                "blocked_nodes": sorted(set(state.get("blocked") or [])),
                "reconciliation_required_nodes": sorted(reconcile),
            }
            success = False
            message = f"节点 {failure.get('node_id')} 执行失败: {failure.get('error')}"
        else:
            success, message = workflow_settlement(
                workflow_schedule(plan, list(range(len(plan.nodes)))),
                state,
                {str(n) for n in state.get("executed") or []},
                {str(n) for n in state.get("blocked") or []},
                StepOutputs,
            )
        return WorkflowRunResult(
            plan_id=plan.plan_id,
            success=success,
            node_results=node_results,
            final_context=state,
            message=message,
        )

    # -- checkpoint / events -------------------------------------------------------

    def _stream_run(
        self,
        graph: Any,
        plan: PlanGraph,
        initial: dict[str, Any],
        checkpointer: CheckpointStore | None,
        parallel: bool = True,
        receipts_authoritative: bool = False,
    ) -> dict[str, Any]:
        """Stream ``stream_mode="values"`` and preserve progress and replay barriers.

        Settled failures may resume from their successful siblings. An unknown or
        interaction-pending receipt retains the whole superstep, including its stop
        boundary, so a restart cannot silently authorize replay. The last yielded
        value is the final graph state (equivalent to ``invoke``).

        When ``parallel=True``, real same-superstep batches containing more than one
        low-risk AND idempotent node are recorded under ``parallel_batches`` in the
        final context.
        """
        from xcagi_core import WorkflowStream

        readers = {n.node_id for n in plan.nodes if _ReadersWriterGate.is_reader(n)}
        stream = WorkflowStream(readers if parallel else set(), initial, checkpointer is not None)
        final = dict(initial)
        config: dict[str, Any] = {"recursion_limit": self._recursion_limit(plan)}
        graph_input: Any = dict(initial)
        stream_options: dict[str, Any] = {}
        if self._native_checkpointer is not None:
            from langgraph.channels import BinaryOperatorAggregate
            from langgraph.types import Overwrite

            config["configurable"] = {"thread_id": self._thread_id}
            snapshot = graph.get_state(config)
            if snapshot.values:
                saved = snapshot.values
                # SQL receipts can precede the graph checkpoint on a crash.
                if stream.resume_pending(
                    initial, saved, receipts_authoritative, bool(snapshot.next), _INTERNAL_CHANNELS
                ):
                    graph_input = None  # native pending-task recovery
                    final = dict(saved)
                else:
                    # Approval answers and safe retries are new inputs on the
                    # same thread. Replace reducers, retaining immutable native
                    # history while excluding failed/unapproved nodes from done.
                    graph_input = {
                        key: Overwrite(value)
                        if isinstance(graph.channels[key], BinaryOperatorAggregate)
                        else value
                        for key, value in initial.items()
                    }
            stream_options["durability"] = "sync"
        for chunk in graph.stream(
            graph_input,
            config=config,
            stream_mode="values",
            **stream_options,
        ):
            final = chunk
            checkpoint = stream.observe(chunk, StepOutputs, copy.deepcopy)
            if checkpointer is not None and checkpoint is not None:
                self._save_checkpoint(checkpointer, plan, checkpoint)
        if batches := stream.take_batches():
            final["parallel_batches"] = [
                {"node_ids": ids, "mode": "parallel_read"} for ids in batches
            ]
        return final

    @staticmethod
    def _save_checkpoint(
        checkpointer: CheckpointStore, plan: PlanGraph, state: dict[str, Any]
    ) -> str:
        return str(
            checkpointer.save_checkpoint(
                plan.plan_id,
                len(state.get("executed") or []),
                dict(state),
                sorted(state.get("executed") or []),
                blocked=sorted(state.get("blocked") or []),
            )
        )

    @staticmethod
    def _replay_from_trace(
        traces: list[dict[str, Any]], outputs: dict[str, Any]
    ) -> list[NodeExecutionResult]:
        from xcagi_core import workflow_trace_retry

        results: list[NodeExecutionResult] = []
        for t in traces:
            nid = t.get("node_id", "")
            retryable, recovery_hint = workflow_trace_retry(t)
            results.append(
                NodeExecutionResult(
                    node_id=nid,
                    success=bool(t.get("success")),
                    tool_id=t.get("tool_id", ""),
                    action=t.get("action", ""),
                    output=dict(outputs.get(nid) or {}),
                    error=t.get("error", ""),
                    retryable=retryable,
                    recovery_hint=recovery_hint,
                )
            )
        return results

    def _emit_state_update(self, result: NodeExecutionResult) -> None:
        status = "succeeded" if result.success else "failed"
        event = {
            "type": "state.update",
            "node_id": result.node_id,
            "status": status,
            "output_summary": _summarize_output(result.output),
        }
        if self._callback is not None:
            try:
                self._callback(event)
            except BOUNDARY_ERRORS:
                logger.exception("state callback failed node=%s", result.node_id)
        if self._publisher is not None:
            try:
                self._publisher.publish_state_update(
                    StateUpdateEvent(
                        node_id=result.node_id,
                        status=status,
                        output_summary=_summarize_output(result.output),
                        runtime="xcagi-langgraph",
                        payload=event,
                    )
                )
            except BOUNDARY_ERRORS:
                logger.exception("state publisher failed node=%s", result.node_id)
