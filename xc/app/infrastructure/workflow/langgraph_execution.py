"""Node execution, branching, results, streaming, and checkpoint mixin."""

from __future__ import annotations

import copy
import time
from dataclasses import fields
from typing import TYPE_CHECKING, Any

from xcagi_core import (
    WORKFLOW_LOCAL_FAILURES,
    workflow_attempts,
    workflow_interaction,
    workflow_rejection,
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
    execution_result_envelopes,
    execution_result_pending_state,
    execution_result_proven_not_executed,
    execution_result_requires_reconciliation,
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


def _interaction_wait_state(output: dict[str, Any]) -> str | None:
    return workflow_interaction(execution_result_envelopes(output, include_execution=True))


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
            node.idempotent is True, min(max_retries, DEFAULT_MAX_ATTEMPTS - 1),
            dispatch, execution_result_envelopes,
        )
        success = output.get("success") is True
        error = "" if success or not errors else errors[-1]
        retries = max(0, len(errors) - int(not success))
        hint = "" if success else self._recovery_hint(node, retryable, deferred, output)
        duration_ms = int((time.perf_counter() - begin) * 1000)
        event: dict[str, Any] = {
            "phase": "finished", **identity, "success": success,
            "duration_ms": duration_ms, "retries": retries,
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
            output.update(requires_confirmation=True, question=question, target_node_id=target_node_id)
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

    def _resolve_successor(self, node: WorkflowNode, output: dict[str, Any]) -> str | None:
        target = self.evaluate_branch(node, output)
        if target is not None:
            return target
        return str(node.next) if node.next is not None else None

    @staticmethod
    def evaluate_branch(node: WorkflowNode, output: dict[str, Any]) -> str | None:
        """Return the target of the first matching branch, else ``None``."""
        if not isinstance(output, dict):
            output = {}
        for branch in node.branches or []:
            if LangGraphExecutionMixin._condition_matches(branch.condition, output):
                return str(branch.target)
        return None

    @staticmethod
    def _condition_matches(condition: dict[str, Any], output: dict[str, Any]) -> bool:
        if not isinstance(condition, dict):
            return False
        key = condition.get("key")
        if key is None or not isinstance(key, str):
            return False
        expected = condition.get("equals", condition.get("value"))
        return output.get(key) == expected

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
        # Rust projects every unsettled effect (including unknown) to a pending
        # state. Interaction flags also cover embedded execution summaries.
        return (
            success is True
            and not execution_result_pending_state(output)
            and not _interaction_wait_state(output)
        )

    def _to_run_result(self, plan: PlanGraph, state: dict[str, Any]) -> WorkflowRunResult:
        node_results = [NodeExecutionResult(**dict(r)) for r in (state.get("results") or [])]

        def finish(success: bool, message: str) -> WorkflowRunResult:
            return WorkflowRunResult(
                plan_id=plan.plan_id,
                success=success,
                node_results=node_results,
                final_context=state,
                message=message,
            )

        failure = state.get("failure")
        if failure:
            latest = {result.node_id: result for result in node_results}
            completed = sorted(
                node_id
                for node_id, result in latest.items()
                if self._settled_node_success(result.success, result.output)
            )
            state["workflow_status"] = {
                "state": "failed",
                "failed_node_id": failure.get("node_id"),
                "message": failure.get("error"),
                "recovery_hint": failure.get("recovery_hint"),
                "partial_completion": bool(completed),
                "completed_nodes": completed,
                "failed_nodes": sorted(
                    node_id for node_id, result in latest.items() if not result.success
                ),
                "remaining_nodes": sorted({node.node_id for node in plan.nodes} - set(completed)),
                "blocked_nodes": sorted(set(state.get("blocked") or [])),
                "reconciliation_required_nodes": sorted(
                    node_id
                    for node_id, result in latest.items()
                    if execution_result_requires_reconciliation(result.output)
                ),
            }
            return finish(False, f"节点 {failure.get('node_id')} 执行失败: {failure.get('error')}")

        executed = {str(node_id) for node_id in (state.get("executed") or [])}
        blocked = {str(node_id) for node_id in (state.get("blocked") or [])}
        topology = workflow_schedule(plan, list(range(len(plan.nodes))))
        blocked, unresolved = topology.unfinished(executed, blocked)
        state["executed"] = sorted(executed)
        state["blocked"] = sorted(blocked)

        outputs = state.get("node_outputs") or {}
        waiting_approval: list[str] = []
        waiting_user: list[str] = []
        if isinstance(outputs, dict):
            for node_id in executed:
                output = outputs.get(node_id)
                if not isinstance(output, dict):
                    continue
                wait_state = _interaction_wait_state(output)
                if wait_state == "waiting_approval":
                    waiting_approval.append(node_id)
                elif wait_state == "waiting_user":
                    waiting_user.append(node_id)

        if waiting_approval or waiting_user:
            status = "waiting_approval" if waiting_approval else "waiting_user"
            waiting_ids = sorted(waiting_approval or waiting_user)
            state["workflow_status"] = {
                "state": status,
                "waiting_node_ids": waiting_ids,
                "pending_nodes": unresolved,
                "message": "工作流等待审批" if waiting_approval else "工作流等待用户确认",
            }
            return finish(False, state["workflow_status"]["message"])

        if unresolved:
            message = f"工作流执行进入死端，未完成节点：{', '.join(unresolved)}"
            state["blocked"] = sorted(blocked | set(unresolved))
            state["failure"] = {
                "node_id": "__xcagi_schedule__",
                "error": message,
                "recovery_hint": "检查计划依赖与分支结果后重新规划；不要把未执行节点报告为成功。",
            }
            state["workflow_status"] = {
                "state": "blocked",
                "blocked_nodes": unresolved,
                "message": message,
                "recovery_hint": state["failure"]["recovery_hint"],
            }
            return finish(False, message)

        state["workflow_status"] = {
            "state": "completed",
            "executed_nodes": sorted(executed),
            "message": "工作流执行完成",
        }
        return finish(True, "工作流执行完成")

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
        last_saved = len(initial.get("executed") or [])
        checkpointed_nodes = set(initial.get("executed") or [])
        final = dict(initial)
        reader_ids = {n.node_id for n in plan.nodes if _ReadersWriterGate.is_reader(n)}
        batches: list[dict[str, Any]] = []
        prev_executed = set(initial.get("executed") or [])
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
                if saved.get("plan_audit") != initial.get("plan_audit"):
                    raise ValueError("原生检查点未绑定当前已审核计划，拒绝恢复")
                # The business receipt is committed before the graph checkpoint.
                # A crash between them must seed the confirmed SQL projection,
                # rather than dispatch an already-completed write once more.
                same_receipts = set(saved.get("executed") or []) == prev_executed and all(
                    (saved.get("node_outputs") or {}).get(node_id)
                    == (initial.get("node_outputs") or {}).get(node_id)
                    for node_id in prev_executed
                )
                same_inputs = all(
                    saved.get(key) == value
                    for key, value in initial.items()
                    if key not in _INTERNAL_CHANNELS
                )
                if not receipts_authoritative or (
                    snapshot.next and same_receipts and same_inputs and not saved.get("failure")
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
            executed = chunk.get("executed") or []
            failure = chunk.get("failure") or {}
            if len(executed) > last_saved and checkpointer is not None:
                unsettled = any(
                    not self._settled_node_success(True, output)
                    for output in (chunk.get("node_outputs") or {}).values()
                    if isinstance(output, dict)
                )
                if failure and not unsettled:
                    # Parallel readers may share a failed LangGraph superstep.
                    # Persist only verified successful results from that batch so
                    # resume never replays them and never treats the failed node as
                    # complete.
                    latest = {
                        str(result.get("node_id") or ""): result
                        for result in (chunk.get("results") or [])
                        if isinstance(result, dict) and result.get("node_id")
                    }
                    successful_ids = checkpointed_nodes | {
                        key for key, result in latest.items()
                        if isinstance(result.get("output"), dict)
                        and self._settled_node_success(result.get("success") is True, result["output"])
                    }
                    if successful_ids != checkpointed_nodes:
                        partial = copy.deepcopy(chunk)
                        partial["executed"] = sorted(successful_ids)
                        partial["node_outputs"] = {
                            node_id: value
                            for node_id, value in (partial.get("node_outputs") or {}).items()
                            if node_id in successful_ids
                        }
                        partial["blocked"] = []
                        partial["failure"] = {}
                        partial["workflow_status"] = {"state": "running"}
                        self._save_checkpoint(checkpointer, plan, partial)
                        last_saved = len(successful_ids)
                        checkpointed_nodes = successful_ids
                else:
                    self._save_checkpoint(checkpointer, plan, chunk)
                    last_saved = len(executed)
                    checkpointed_nodes = set(executed)
            cur = set(executed)
            batch = sorted(cur - prev_executed)
            prev_executed = cur
            if parallel and len(batch) > 1 and all(nid in reader_ids for nid in batch):
                batches.append({"node_ids": batch, "mode": "parallel_read"})
        if parallel and batches:
            final["parallel_batches"] = batches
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
        results: list[NodeExecutionResult] = []
        for t in traces:
            nid = t.get("node_id", "")
            stored_retryable = t.get("retryable")
            retry_evidence_complete = type(stored_retryable) is bool
            recovery_hint = t.get("recovery_hint", "")
            if not retry_evidence_complete:
                recovery_hint = (
                    f"{recovery_hint}；" if recovery_hint else ""
                ) + "历史 trace 缺少有效的 retryable 证据，回放按不可重试展示；请先核对原执行回执"
            results.append(
                NodeExecutionResult(
                    node_id=nid,
                    success=bool(t.get("success")),
                    tool_id=t.get("tool_id", ""),
                    action=t.get("action", ""),
                    output=dict(outputs.get(nid) or {}),
                    error=t.get("error", ""),
                    retryable=stored_retryable if retry_evidence_complete else False,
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
