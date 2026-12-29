"""Graph construction, invocation, routing, and state-schema mixin."""

from __future__ import annotations

import operator
from copy import deepcopy
from typing import TYPE_CHECKING, Annotated, Any, TypedDict, cast

from xcagi_core import WorkflowSchedule, workflow_advance, workflow_release

from app.application.workflow.ports import CheckpointStore
from app.application.workflow.workflow_types import (
    NodeExecutionResult,
    PlanGraph,
    StateField,
    StateSchema,
    WorkflowNode,
    WorkflowRunResult,
    _plan_order,
    apply_state_schema,
    plan_fingerprint,
    workflow_schedule,
)
from app.domain.task_lifecycle.results import StepOutputs
from app.infrastructure.workflow.langgraph_runtime import (
    _INTERNAL_CHANNELS,
    END,
    START,
    StateGraph,
    _merge_dict,
    _ReadersWriterGate,
)


class LangGraphConstructionMixin:
    _state_schema: StateSchema | None
    _callback: Any
    _native_checkpointer: Any
    _thread_id: str

    if TYPE_CHECKING:

        def _execute_node(
            self, node: WorkflowNode, state: dict[str, Any], max_retries: int
        ) -> NodeExecutionResult: ...
        @staticmethod
        def _failure_is_local(node: WorkflowNode, result: NodeExecutionResult) -> bool: ...
        @staticmethod
        def _settled_node_success(success: bool, output: dict[str, Any]) -> bool: ...
        @staticmethod
        def _trace_entry(result: NodeExecutionResult) -> dict[str, Any]: ...
        def _result_dict(self, result: NodeExecutionResult) -> dict[str, Any]: ...
        def _emit_state_update(self, result: NodeExecutionResult) -> None: ...
        def _to_run_result(
            self, plan: PlanGraph, final_state: dict[str, Any]
        ) -> WorkflowRunResult: ...
        def _stream_run(
            self,
            graph: Any,
            plan: PlanGraph,
            initial: dict[str, Any],
            checkpointer: CheckpointStore | None,
            parallel: bool = True,
            receipts_authoritative: bool = False,
        ) -> dict[str, Any]: ...
        @staticmethod
        def _save_checkpoint(
            checkpointer: CheckpointStore, plan: PlanGraph, state: dict[str, Any]
        ) -> str: ...
        @staticmethod
        def _replay_from_trace(
            traces: list[dict[str, Any]], outputs: dict[str, Any]
        ) -> list[NodeExecutionResult]: ...

    def build_graph(
        self,
        plan: PlanGraph,
        *,
        runtime_context: dict[str, Any] | None = None,
        state_schema: StateSchema | None = None,
        max_retries: int = 1,
        parallel: bool = True,
    ) -> StateGraph:
        """Compile-stage: build the vendored ``StateGraph`` for ``plan`` (uncompiled)."""
        order, error = _plan_order(plan)
        if error:
            raise ValueError(f"工作流计划无效：{error}")
        # Only simple reader forests can use LangGraph's fan-out. Mixed
        # AND/OR edges require all route receipts before releasing a join.
        writers = {n.node_id for n in plan.nodes if not _ReadersWriterGate.is_reader(n)}
        topology = workflow_schedule(plan, order, writers=writers)
        serial_scheduler = not parallel or topology.serial()
        if serial_scheduler and "__xcagi_schedule__" in {node.node_id for node in plan.nodes}:
            raise ValueError("计划节点占用了 LangGraph 调度保留标识")
        gate = _ReadersWriterGate(parallel)
        effective = state_schema or self._state_schema
        graph = StateGraph(self._schema(runtime_context, effective))
        for node in plan.nodes:
            graph.add_node(
                node.node_id,
                self._make_node_fn(node, max_retries, topology, gate, effective),
            )
        if serial_scheduler:
            self._add_serial_scheduler(graph, plan, topology)
        else:
            self._add_edges(graph, plan, topology)
        return graph

    def compile_graph(
        self,
        plan: PlanGraph,
        *,
        runtime_context: dict[str, Any] | None = None,
        state_schema: StateSchema | None = None,
        max_retries: int = 1,
        parallel: bool = True,
    ) -> Any:
        """Compile the vendored graph (raises if the plan structure is invalid)."""
        return self.build_graph(
            plan,
            runtime_context=runtime_context,
            state_schema=state_schema,
            max_retries=max_retries,
            parallel=parallel,
        ).compile(checkpointer=self._native_checkpointer)

    def invoke_graph(
        self,
        plan: PlanGraph,
        runtime_context: dict[str, Any] | None = None,
        state_schema: StateSchema | None = None,
        max_retries: int = 1,
        parallel: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Compile and invoke the graph, returning the final graph state."""
        graph = self.compile_graph(
            plan,
            runtime_context=runtime_context,
            state_schema=state_schema,
            max_retries=max_retries,
            parallel=parallel,
        )
        return cast(
            "dict[str, Any]",
            graph.invoke(
                self._initial_state(runtime_context),
                config={
                    "recursion_limit": self._recursion_limit(plan),
                    "configurable": {"thread_id": self._thread_id},
                },
                **kwargs,
            ),
        )

    # -- WorkflowRuntime execution path ----------------------------------------

    def run(
        self,
        plan: PlanGraph,
        runtime_context: dict[str, Any] | None = None,
        max_retries: int = 1,
        tool_registry: dict[str, Any] | None = None,
        user_id: str | None = None,
        state_schema: StateSchema | None = None,
        parallel: bool = True,
        checkpointer: CheckpointStore | None = None,
        state_event_callback: Any | None = None,
    ) -> WorkflowRunResult:
        submitted_plan_sha256 = plan_fingerprint(plan)
        registry_validated = tool_registry is not None
        if tool_registry is not None:
            from app.application.workflow.planning_graph_policy import validate_required_params

            plan = deepcopy(plan)
            if error := validate_required_params(
                plan, tool_registry, unavailable_action="未注册的工具动作"
            ):
                raise ValueError(f"工作流计划无效：{error}")
        self._callback = state_event_callback
        try:
            initial = self._initial_state(runtime_context)
            initial["plan_audit"] = self._plan_audit_record(
                plan, submitted_plan_sha256, registry_validated
            )
            return self._run_checked(
                plan,
                initial,
                checkpointer,
                max_retries,
                state_schema,
                parallel,
                receipts_authoritative="executed" in (runtime_context or {}),
            )
        finally:
            self._callback = None

    def resume_run(
        self,
        plan: PlanGraph,
        checkpoint_id: str,
        *,
        checkpointer: CheckpointStore,
        max_retries: int = 1,
        state_schema: StateSchema | None = None,
        parallel: bool = True,
    ) -> WorkflowRunResult:
        cp = checkpointer.get_checkpoint(plan.plan_id, checkpoint_id)
        if cp is None:
            return WorkflowRunResult(
                plan_id=plan.plan_id,
                success=False,
                message=f"checkpoint 不存在: {checkpoint_id}",
            )
        initial = self._checkpoint_state(cp)
        from xcagi_core import workflow_restore

        def refresh(submitted: str, registered: bool):
            candidate = deepcopy(plan)
            if registered:
                from app.application.workflow.planning_graph_policy import validate_required_params
                from app.application.workflow_registry_app import get_workflow_tool_registry

                if error := validate_required_params(
                    candidate,
                    get_workflow_tool_registry(),
                    unavailable_action="恢复计划中的工具动作已失效",
                ):
                    return None, f"恢复计划复核失败：{error}"
            return candidate, self._plan_audit_record(candidate, submitted, registered)

        candidate, audit = workflow_restore(
            initial.get("plan_audit"), plan, plan_fingerprint, refresh
        )
        if candidate is None:
            return WorkflowRunResult(plan_id=plan.plan_id, success=False, message=audit)
        initial["plan_audit"] = audit
        return self._run_checked(
            candidate, initial, checkpointer, max_retries, state_schema, parallel
        )

    def _run_checked(
        self,
        plan: PlanGraph,
        initial: dict[str, Any],
        checkpointer: CheckpointStore | None,
        max_retries: int,
        state_schema: StateSchema | None,
        parallel: bool,
        *,
        receipts_authoritative: bool = False,
    ) -> WorkflowRunResult:
        from xcagi_core import workflow_save_terminal

        graph = self.compile_graph(
            plan,
            runtime_context=initial,
            state_schema=state_schema,
            max_retries=max_retries,
            parallel=parallel,
        )
        final = self._stream_run(
            graph,
            plan,
            dict(initial),
            checkpointer,
            parallel=parallel,
            receipts_authoritative=receipts_authoritative,
        )
        result = self._to_run_result(plan, final)
        status = (final.get("workflow_status") or {}).get("state")
        if checkpointer is not None and workflow_save_terminal(result.success, status):
            self._save_checkpoint(checkpointer, plan, final)
        return result

    @staticmethod
    def _plan_audit_record(
        plan: PlanGraph, submitted_plan_sha256: str, registry_validated: bool
    ) -> dict[str, Any]:
        """Structured, deterministic evidence that the graph was audited before dispatch."""
        return {
            "passed": True,
            "plan_sha256": plan_fingerprint(plan),
            "submitted_plan_sha256": submitted_plan_sha256,
            "registry_validated": registry_validated,
            "node_count": len(plan.nodes),
            "actions": [
                {"node_id": node.node_id, "tool_id": node.tool_id, "action": node.action}
                for node in plan.nodes
            ],
        }

    def replay_run(
        self,
        plan_id: str,
        checkpoint_id: str | None = None,
        *,
        checkpointer: CheckpointStore,
    ) -> WorkflowRunResult:
        if checkpoint_id is None:
            cp = checkpointer.latest_checkpoint(plan_id)
        else:
            cp = checkpointer.get_checkpoint(plan_id, checkpoint_id)
        if cp is None:
            return WorkflowRunResult(
                plan_id=plan_id,
                success=False,
                message="checkpoint 不存在，无法重放",
            )
        rc = dict(cp.get("runtime_context") or {})
        results = rc.get("results") or []
        if results:
            node_results = [NodeExecutionResult(**dict(r)) for r in results]
        else:
            node_results = self._replay_from_trace(
                rc.get("workflow_trace") or [], rc.get("node_outputs") or {}
            )
        ws = rc.get("workflow_status") or {}
        from xcagi_core import workflow_replay_success

        success = workflow_replay_success(bool(node_results), ws.get("state"))
        return WorkflowRunResult(
            plan_id=plan_id,
            success=success,
            node_results=node_results,
            final_context=rc,
            message="重放自 checkpoint（未重新执行）",
        )

    # -- graph construction helpers ---------------------------------------------

    @staticmethod
    def _recursion_limit(plan: PlanGraph) -> int:
        return max(100, len(plan.nodes) * 20)

    def _schema(
        self, runtime_context: dict[str, Any] | None, state_schema: StateSchema | None
    ) -> type[Any]:
        fields: dict[str, Any] = {
            "node_outputs": Annotated[dict, _merge_dict],
            "workflow_trace": Annotated[list, operator.add],
            "workflow_status": Annotated[dict, _merge_dict],
            "executed": Annotated[list, operator.add],
            "blocked": Annotated[list, operator.add],
            "results": Annotated[list, operator.add],
            "failure": Annotated[dict, _merge_dict],
            "message": str,
            "next_node": str,
        }
        # Schema-declared keys get graph channels that mirror their merge semantics
        # (append → list reducer, merge_dict → dict reducer, set → LastValue).
        effective = state_schema or self._state_schema
        if effective is not None:
            for sf in effective.fields.values():
                fields.setdefault(sf.key, self._channel_for(sf))
        # Plain runtime_context keys are opaque LastValue channels.
        for extra in (runtime_context,):
            if extra:
                for key in extra:
                    fields.setdefault(key, Any)
        # The functional TypedDict constructor intentionally accepts runtime fields;
        # expose the resulting class to LangGraph without pretending it is a static
        # TypedDict declaration.
        typed_dict_factory = cast(Any, TypedDict)
        return cast("type[Any]", typed_dict_factory("XCAGIWorkflowState", fields))

    @staticmethod
    def _channel_for(sf: StateField) -> Any:
        """Return the graph-channel annotation matching a field's merge semantics."""
        if sf.merge == "append":
            return Annotated[list, operator.add]
        if sf.merge == "merge_dict":
            return Annotated[dict, _merge_dict]
        return Any

    @staticmethod
    def _contribute(sf: StateField, value: Any) -> Any:
        """Shape a node output value into the update a merge-semantics channel expects."""
        if sf.merge == "append":
            return [value]
        return value

    def _initial_state(self, runtime_context: dict[str, Any] | None) -> dict[str, Any]:
        state = dict(runtime_context or {})
        state.setdefault("node_outputs", {})
        state.setdefault("workflow_trace", [])
        state.setdefault("workflow_status", {})
        state.setdefault("executed", [])
        state.setdefault("blocked", [])
        state.setdefault("results", [])
        if self._native_checkpointer is not None:
            # A new input on an existing native thread must clear old failure
            # channels; stateless runs retain their existing context shape.
            state.setdefault("failure", {})
            state.setdefault("message", "")
            state.setdefault("next_node", "")
        return state

    @staticmethod
    def _checkpoint_state(cp: dict[str, Any]) -> dict[str, Any]:
        rc = dict(cp.get("runtime_context") or {})
        rc.setdefault("executed", list(cp.get("executed_nodes") or []))
        rc.setdefault("blocked", list(cp.get("blocked") or []))
        rc.setdefault("node_outputs", {})
        rc.setdefault("workflow_trace", [])
        rc.setdefault("workflow_status", {})
        rc.setdefault("results", [])
        return rc

    def _add_edges(self, graph: StateGraph, plan: PlanGraph, topology: WorkflowSchedule) -> None:
        roots, children = topology.forest()
        for root in roots:
            graph.add_edge(START, root)
        for node in plan.nodes:
            nid = node.node_id
            targets = children.get(nid, [])
            graph.add_conditional_edges(
                nid,
                self._make_route_fn(nid, targets),
                {**{t: t for t in targets}, "__end__": END},
            )

    def _add_serial_scheduler(
        self, graph: StateGraph, plan: PlanGraph, topology: WorkflowSchedule
    ) -> None:
        schedule_id = "__xcagi_schedule__"
        nodes = {node.node_id: node for node in plan.nodes}

        def schedule(state: dict[str, Any]) -> dict[str, Any]:
            decision = workflow_advance(topology, state, nodes, StepOutputs)
            if decision is None:
                return {"next_node": "__end__"}
            target, newly_blocked, missing = decision
            if missing:
                return {
                    "next_node": "__end__",
                    "blocked": newly_blocked,
                    "failure": {
                        "node_id": target,
                        "error": "条件路由缺少已执行节点的结果证据",
                        "recovery_hint": "检查 checkpoint 中的路由输出后再恢复。",
                    },
                    "workflow_status": {"state": "blocked", "message": "路由证据不完整"},
                }
            if target is None:
                return {
                    "next_node": "__end__",
                    "blocked": newly_blocked,
                    "failure": {
                        "node_id": schedule_id,
                        "error": "LangGraph 无法找到满足依赖与路由条件的后续节点",
                        "recovery_hint": "计划已暂停；请检查依赖和分支证据后重新规划。",
                    },
                    "workflow_status": {"state": "blocked", "message": "计划执行进入死端"},
                }
            return {"next_node": target, "blocked": newly_blocked}

        def route(state: dict[str, Any]) -> str:
            target = str(state.get("next_node") or "__end__")
            return target if target in nodes else "__end__"

        # The state schema is generated at runtime, so its TypedDict is not static.
        cast(Any, graph).add_node(schedule_id, schedule)
        graph.add_edge(START, schedule_id)
        for nid in nodes:
            graph.add_edge(nid, schedule_id)
        graph.add_conditional_edges(
            schedule_id,
            route,
            {**{nid: nid for nid in nodes}, "__end__": END},
        )

    @staticmethod
    def _make_route_fn(nid: str, successors: list[str]) -> Any:
        def route(state: dict[str, Any]) -> Any:
            return (
                successors
                if workflow_release(state, nid, StepOutputs) and successors
                else "__end__"
            )

        return route

    def _make_node_fn(
        self,
        node: WorkflowNode,
        max_retries: int,
        topology: WorkflowSchedule,
        gate: _ReadersWriterGate,
        effective_schema: StateSchema | None = None,
    ) -> Any:
        nid = node.node_id
        schema_fields = effective_schema.fields if effective_schema is not None else {}

        def fn(state: dict[str, Any]) -> dict[str, Any]:
            if nid in (state.get("blocked") or []) or nid in (state.get("executed") or []):
                return {}
            node_state = {**state, "_langgraph_node_id": nid}
            result = gate.execute(node, self._execute_node, node_state, max_retries)
            update: dict[str, Any] = {
                "executed": [nid],
                "results": [self._result_dict(result)],
                "node_outputs": {nid: result.output},
                "workflow_trace": [self._trace_entry(result)],
            }
            if result.success:
                update["workflow_status"] = {"state": "running", "last_node": nid}
                # StateSchema writes: only schema-declared keys of a successful
                # node output become graph-state writes. Each original value is
                # validated fail-closed via apply_state_schema (raises ValueError
                # on type/merge mismatch — never silently dropped).
                settled = schema_fields and self._settled_node_success(
                    result.success, result.output
                )
                for key, sf in schema_fields.items() if settled else ():
                    if key in _INTERNAL_CHANNELS or key not in result.output:
                        continue
                    value = result.output[key]
                    if effective_schema is None:  # defensive; schema_fields is empty in this case
                        raise RuntimeError("workflow state schema is unavailable")
                    apply_state_schema({}, effective_schema, writes={key: value})
                    update[key] = self._contribute(sf, value)
            else:
                isolated, update["blocked"] = topology.failure(
                    nid,
                    self._failure_is_local(node, result),
                    set(state.get("executed") or ()),
                    set(state.get("blocked") or ()),
                )
                update["failure"] = {
                    "node_id": nid,
                    "error": result.error,
                    "recovery_hint": result.recovery_hint,
                    **({"isolated": True} if isolated else {"halt": True}),
                }
                update["workflow_status"] = {
                    "state": "failed",
                    "failed_node_id": nid,
                    "message": result.error,
                    "recovery_hint": result.recovery_hint,
                }
            self._emit_state_update(result)
            return update

        return fn

    # -- node execution ----------------------------------------------------------
