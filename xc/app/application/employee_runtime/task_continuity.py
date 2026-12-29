"""Employee continuity adapts the canonical AgentRun; legacy JSON is read-only.

There is no employee-local scheduler, subprocess dispatcher, retry loop, or
mutable ledger here. Historical task identifiers cannot authorize a new run.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import xcagi_core as core

from app.application.employee_runtime.workspace_io import workspace_directory, workspace_file

SOURCE = core.EMPLOYEE_CONTINUITY_SOURCE
CANONICAL_PROTOCOL = core.EMPLOYEE_CONTINUITY_PROTOCOL
CONTINUE_TEXT = core.EMPLOYEE_CONTINUE_TEXT
bound_task_children = core.bound_task_children
bound_task_parent = core.bound_task_parent
Gate = Callable[[str, str, dict[str, Any]], dict[str, Any]]


def _clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _empty_state() -> dict[str, Any]:
    return {
        "tasks": {},
        "handoffs": {},
        "tool_calls": {},
        "events": [],
        "recoveries": [],
        "restarts": [],
        "side_effects": {},
        "conversations": {},
    }


def task_admission_origin(context: dict[str, Any], workspace: str | Path) -> dict[str, str]:
    """Bind an original ledger admission to host execution identity, never request JSON."""
    return {
        "protocol": "employee.task-admission.v1",
        **{
            key: str(context.get(key) or "")
            for key in ("run_id", "step_id", "node_id", "idempotency_key", "user_id", "tenant_id")
        },
        "mod_id": str(context.get("mod_id") or context.get("active_mod_id") or ""),
        "workspace_sha256": hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest(),
    }


def named_tool_timeout_seconds(name: str) -> float | None:
    """ELT skips the short 8s limit; a trusted invocation budget still applies."""
    seconds: float | None = core.named_tool_timeout_seconds(str(name or ""))
    return seconds


def _step_from(task_id: str, raw: dict[str, Any], index: int) -> dict[str, Any]:
    step_id = str(raw.get("step_id") or f"s{index + 1}")
    return {
        "step_id": step_id,
        "name": str(raw.get("name") or step_id),
        "tool": str(raw.get("tool") or "note"),
        "params": dict(raw.get("params") or {}),
        "depends_on": list(raw.get("depends_on") or []),
        "idempotency_key": str(raw.get("idempotency_key") or f"{task_id}:{step_id}"),
        "idempotent": bool(raw.get("idempotent") or False),
        "status": "pending",
        "error_code": "",
        "error_message": "",
        "result_payload": {},
        "tool_call_id": "",
        "skipped_duplicate": False,
    }


def _public_task(task: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = _clone(core.employee_historical_task(task))
    return snapshot


def _blank_evidence() -> dict[str, Any]:
    return {
        "E01_task_id": "",
        "E02_parent_task_id": "",
        "E02_child_task_id": "",
        "E03_handoff_id": "",
        "E04_source_employee": "",
        "E04_target_employee": "",
        "E05_context_snapshot": {},
        "E06_context_version": 0,
        "E07_conversation_id": "",
        "E08_tool_call_id": "",
        "E09_execution_status": "",
        "E10_retry_count": 0,
        "E11_idempotency_key": "",
        "E12_result_payload": {},
        "E13_error_code": "",
        "E13_error_message": "",
        "E14_recovery_record": {},
        "E15_event_timestamp": "",
        "E16_restart_recovery_record": {},
    }


def ledger_path(workspace_root: str | Path) -> Path:
    return Path(workspace_root) / ".xcmax" / "employee_task_ledger.json"


def _failure(code: str, message: str, *, task_id: str = "") -> dict[str, Any]:
    return {
        "success": False,
        "business_success": False,
        "source": SOURCE,
        "task_id": task_id,
        "error_code": code,
        "error_message": message,
        "message": message,
        "retryable": False,
        "evidence": _blank_evidence(),
    }


def _retired(task_id: str = "") -> dict[str, Any]:
    return {
        **_failure(
            "legacy_continuity_reconciliation_required",
            "旧 JSON 任务执行协议已退休；原账本仅可读取验真。请先核对原副作用，不能自动重放。",
            task_id=task_id,
        ),
        "requires_reconciliation": True,
    }


def retired_continuity_command(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Reject retired commands without reading or revealing any original task."""
    route, task_id = core.employee_continuity_route(payload)
    return _retired(task_id) if route == "retired" else None


class TaskContinuityRuntime:
    """Compatibility reader and thin dispatcher; AgentOrchestrator owns execution."""

    def __init__(
        self,
        path: str | Path,
        *,
        workspace: str | Path | None = None,
        runtime_context: dict[str, Any] | None = None,
        gate: Gate | None = None,
    ) -> None:
        self.path = Path(os.path.abspath(path))
        self.workspace = Path(os.path.abspath(workspace or self.path.parent))
        self.path.relative_to(self.workspace)
        self._trusted_context = dict(runtime_context or {})
        self._gate = gate
        self.state = _empty_state()

    def _read(self) -> None:
        try:
            with workspace_directory(self.workspace, self.path.parent) as directory:
                with workspace_file(directory, self.path.name, os.O_RDONLY, "r") as handle:
                    loaded = json.load(handle)
        except FileNotFoundError:
            self.state = _empty_state()
            return
        state = _empty_state()
        if not isinstance(loaded, dict) or any(
            key in loaded and not isinstance(loaded[key], type(value))
            for key, value in state.items()
        ):
            raise ValueError("legacy continuity evidence is malformed")
        state.update(loaded)
        self.state = state

    def pollution_findings(self) -> list[dict[str, str]]:
        tasks = list(self.state["tasks"].values())
        findings = []
        for task in tasks:
            blob = json.dumps(
                {
                    key: task.get(key)
                    for key in (
                        "business_data",
                        "conditions",
                        "requirements",
                        "steps",
                        "context_snapshot",
                    )
                },
                ensure_ascii=False,
                default=str,
            )
            for other in tasks:
                marker = str((other.get("business_data") or {}).get("isolation_marker") or "")
                if other.get("task_id") == task.get("task_id") or not marker or marker not in blob:
                    continue
                if any(
                    other.get(key) != task.get(key)
                    for key in ("tenant_id", "user_id", "root_task_id")
                ):
                    findings.append(
                        {
                            "task_id": task["task_id"],
                            "foreign_task_id": other["task_id"],
                            "marker": marker,
                        }
                    )
        return findings

    def duplicate_side_effects(self) -> list[str]:
        return [
            key
            for key, value in self.state["side_effects"].items()
            if int(value.get("invocations") or 0) > 1
        ]

    def orphans(self) -> list[str]:
        tasks = self.state["tasks"]
        missing = []
        for task in tasks.values():
            if task.get("parent_task_id") and task["parent_task_id"] not in tasks:
                missing.append(task["task_id"])
            missing.extend(child for child in task.get("child_task_ids", []) if child not in tasks)
        return missing

    def dispatch(
        self,
        employee_id: str,
        text: str,
        payload: dict[str, Any],
        *,
        user_id: Any = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        from app.infrastructure.auth.agent_mod_scope import validate_actor_context

        operation, task_id = core.employee_continuity_route(payload)
        if operation == "retired":
            return _retired(task_id)
        context = dict(self._trusted_context)
        denial = validate_actor_context(context)
        if denial:
            return _failure(denial["error_code"], denial["message"])
        if (user_id not in (None, "", 0) and str(user_id) != str(context.get("user_id"))) or (
            session_id and session_id != context.get("session_id")
        ):
            return _failure("continuity_scope_mismatch", "任务身份或会话与已授权范围不一致")
        if operation == "history":
            return self._read_legacy(employee_id, task_id, context)
        if (
            context.get("employee_id") != employee_id
            or not isinstance(context.get("employee_tool_allowlist"), list)
            or not context.get("_employee_gate_contract")
            or self._gate is None
        ):
            return _failure("continuity_tool_scope_missing", "任务缺少原员工的工具与参数授权范围")
        if any(
            context.get(key) is not None
            and os.path.abspath(str(context[key])) != str(self.workspace)
            for key in ("workspace_root", "workspace_path")
        ):
            return _failure("continuity_scope_mismatch", "任务工作区与已授权范围不一致")
        context.update(workspace_root=str(self.workspace), workspace_path=str(self.workspace))
        from app.application.agent_orchestrator.orchestrator import AgentOrchestrator

        if operation == "invalid_start":
            return _retired(task_id)
        orchestrator = AgentOrchestrator()
        if operation == "start":
            return self._start(orchestrator, employee_id, text, payload, context)
        run = orchestrator.get_run(task_id)
        if run is None or not self._matches(run, employee_id, context):
            return _failure("continuity_run_unavailable", "当前范围没有可核验的原任务")
        for step in run.steps:
            if denied := self._authorize(step.tool_id, step.action, step.params, context):
                return denied
        # A new chat/tool request may ask about this run, but must never replace
        # its original admission, parent, turn, step, idempotency key, or budgets.
        # The current actor and current employee gate were revalidated above.
        actor_binding = context.get("_actor_authorization")
        mod_binding = context.get("_mod_authorization")
        context = dict(run.metadata.get("runtime_context") or {})
        try:
            if operation == "pause":
                run = orchestrator.pause_run(task_id, requested_by=str(context["user_id"]))
            elif operation == "cancel":
                run = orchestrator.cancel_run(task_id, requested_by=str(context["user_id"]))
            elif operation == "resume":
                resume, check_effects = core.employee_continuity_resume(
                    run.status, run.metadata.get("control")
                )
                if not resume:
                    return _project_run(run, employee_id)
                from app.application.agent_orchestrator.run_lifecycle import (
                    continuation_conversation_error,
                    safe_continuation_error,
                )

                if error := continuation_conversation_error(run, context):
                    return _failure("continuity_reconciliation_required", error, task_id=task_id)
                if check_effects and (error := safe_continuation_error(run)):
                    return _failure("continuity_reconciliation_required", error, task_id=task_id)
                from app.application.agent_orchestrator.task_execution_repository import (
                    get_task_execution_repository,
                )

                run = orchestrator.resume_run(
                    task_id,
                    requested_by=str(context["user_id"]),
                    runtime_context=context,
                    execution_queue=get_task_execution_repository(),
                    authenticated_binding=mod_binding,
                    authenticated_actor_binding=actor_binding,
                )
            elif operation == "retry_step":
                run = orchestrator.retry_run(
                    task_id,
                    requested_by=str(context["user_id"]),
                    runtime_context=context,
                    authenticated_binding=mod_binding,
                    authenticated_actor_binding=actor_binding,
                )
            if operation in {"resume", "retry_step"} and run and run.status == "queued":
                from app.application.agent_orchestrator.task_dispatcher import (
                    notify_agent_task_dispatcher,
                )

                notify_agent_task_dispatcher()
        except ValueError as exc:
            return _failure("continuity_reconciliation_required", str(exc), task_id=task_id)
        return _project_run(run, employee_id)

    def _read_legacy(
        self, employee_id: str, task_id: str, context: dict[str, Any]
    ) -> dict[str, Any]:
        self._read()
        task = self.state["tasks"].get(task_id)
        if task is None or not core.employee_history_allowed(task, context, employee_id):
            return _failure("continuity_run_unavailable", "当前范围没有可读取的原任务")
        return {
            "success": True,
            "business_success": False,
            "source": SOURCE,
            "task_id": task_id,
            "employee_id": employee_id,
            "task": _public_task(task),
            "read_only": True,
            "validation_scope": "historical_evidence",
            "independent_verified": False,
            "requires_reconciliation": True,
        }

    def _authorize(
        self, tool_id: str, action: str, params: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any] | None:
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial
        from app.application.agent_orchestrator.tool_spec import validate_tool_call

        validation = validate_tool_call(tool_id, action, params)
        if not validation.ok:
            return _failure(validation.error_code, validation.message)
        if denied := actor_tool_denial(tool_id, action, context, params):
            return _failure(
                str(denied.get("error_code")), str(denied.get("message") or "工具未获授权")
            )
        verdict = self._gate(tool_id, action, dict(params)) if self._gate else None
        if not isinstance(verdict, dict) or verdict.get("ok") is not True:
            return _failure("employee_gate_denied", "原员工参数或工作空间范围拒绝执行")
        return None

    def _start(
        self,
        orchestrator: Any,
        employee_id: str,
        text: str,
        payload: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
        from app.application.workflow.workflow_types import (
            PlanGraph,
            WorkflowNode,
            plan_to_dict,
            validate_plan_graph,
        )
        from app.domain.task_lifecycle.agent_runtime_contract import (
            canonical_digest as canonical_hash,
        )

        nodes = core.employee_continuity_nodes(
            payload.get("steps"),
            lambda tool, action, params: self._authorize(tool, action, params, context),
            get_tool_action_spec,
            WorkflowNode,
            _failure,
        )
        if isinstance(nodes, dict):
            return nodes
        origin = task_admission_origin(context, self.workspace)
        plan = PlanGraph(
            plan_id="employee-continuity",
            intent=str(payload.get("goal") or text),
            nodes=nodes,
            metadata={
                "source": SOURCE,
                "employee_continuity_protocol": CANONICAL_PROTOCOL,
                "employee_id": employee_id,
                "workspace_sha256": origin["workspace_sha256"],
                "runtime_allowed_actions": list(context["employee_tool_allowlist"]),
                "employee_gate_contract": context["_employee_gate_contract"],
            },
        )
        if errors := validate_plan_graph(plan):
            return _failure("continuity_plan_invalid", str(errors))
        # The trusted invocation scopes retries. An optional caller request key is
        # only data in that scope; it cannot change owner, plan, or authorization.
        plan.plan_id = (
            "employee-continuity-"
            + canonical_hash(
                {
                    "plan": plan_to_dict(plan),
                    "origin": origin,
                    "turn_id": str(context.get("turn_id") or ""),
                    "request_key": str(payload.get("request_id") or ""),
                }
            )[:32]
        )
        parent_id = str(context.get("run_id") or "")
        if parent_id:
            parent = orchestrator.get_run(parent_id)
            if parent is None or not core.employee_continuity_bound(parent, context, None):
                return _failure(
                    "continuity_parent_unavailable", "原父任务身份无法核验，未启动子任务"
                )
            context["parent_run_id"] = parent_id
            from app.application.agent_orchestrator.task_context import task_context_of

            parent_task = task_context_of(parent)
            context["parent_task_id"] = parent_task["task_id"]
            context["root_run_id"] = parent_task["root_run_id"]
        run = orchestrator.start_run_from_plan(
            user_id=str(context["user_id"]), message=text, plan=plan, runtime_context=context
        )
        if parent_id and not orchestrator.attach_child_run(parent_id, run):
            return _failure(
                "continuity_child_unbound",
                "子任务执行回执未绑定原父任务，请核对原任务",
                task_id=run.run_id,
            )
        return _project_run(run, employee_id)

    def _matches(self, run: Any, employee_id: str, context: dict[str, Any]) -> bool:
        from app.domain.task_lifecycle.agent_runtime_contract import (
            canonical_digest as canonical_hash,
        )

        proof = (
            employee_id,
            task_admission_origin({}, self.workspace)["workspace_sha256"],
            canonical_hash,
        )
        return core.employee_continuity_bound(run, context, proof)


def _project_run(run: Any, employee_id: str) -> dict[str, Any]:
    from app.application.agent_orchestrator.plan_revision import effect_safe_completion_steps
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.application.agent_orchestrator.run_audit_scope import child_result_state
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    if run is None:
        return _failure("continuity_run_unavailable", "原任务已不可用")
    verified = summarize_verification(run)
    business = (run.final_output or {}).get("business_result") or {}
    accepted, completed, independent = core.employee_continuity_receipt(
        run.status, effect_safe_completion_steps(run), verified, business
    )
    state = child_result_state(run)
    return {
        "source": SOURCE,
        "employee_id": employee_id,
        "task_id": run.run_id,
        "agent_run_id": run.run_id,
        "plan_id": run.plan_id,
        "status": run.status,
        "state_dimensions": run_state_dimensions(run),
        "execution_state": state,
        "pending_approval": state == "waiting_approval",
        "success": accepted,
        "business_success": completed,
        "result_payload": _clone(run.final_output),
        "validation_scope": "canonical_agent_run",
        "independent_verified": independent,
        "verification": verified,
        "error_code": run.error,
        "steps": [
            {
                "step_id": step.step_id,
                "node_id": step.node_id,
                "tool_id": step.tool_id,
                "action": step.action,
                "status": step.status,
            }
            for step in run.steps
        ],
    }


def load_employee_task_ledger(workspace_root: str | Path) -> dict[str, Any]:
    runtime = TaskContinuityRuntime(ledger_path(workspace_root), workspace=workspace_root)
    runtime._read()
    return runtime.state


def audit_employee_task_ledger(workspace_root: str | Path) -> dict[str, Any]:
    """Read the durable ledger from disk. Does not trust an in-memory object."""
    runtime = TaskContinuityRuntime(ledger_path(workspace_root), workspace=workspace_root)
    runtime._read()
    pollution = runtime.pollution_findings()
    duplicates = runtime.duplicate_side_effects()
    return {
        "pollution": len(pollution),
        "duplicate_side_effects": len(duplicates),
        "orphan_count": len(runtime.orphans()),
    }


def _action(task: str, body: dict[str, Any]) -> str | None:
    return core.employee_continuity_action(
        str(task or ""), str(body.get("continuity_action") or ""), "steps" in body
    )


def continuity_requested(task: str, input_data: dict[str, Any] | None) -> bool:
    """Pure selector; callers establish employee authority before dispatching."""
    return _action(task, input_data or {}) is not None


def continuity_command(task: str, payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize only explicit continuity input; this performs no I/O or authorization."""
    body = dict(payload or {})
    if (action := _action(task, body)) is None:
        return None
    body["op"] = action
    return body


def maybe_continue_employee_task(
    employee_id: str,
    task: str,
    payload: dict[str, Any] | None,
    *,
    user_id: Any = "",
    session_id: str | None = None,
    workspace_root: str | Path | None = None,
    runtime_context: dict[str, Any] | None = None,
    gate: Gate | None = None,
) -> dict[str, Any] | None:
    """Ordinary chat is untouched; explicit continuity uses the original core."""
    body = continuity_command(task, payload)
    if body is None:
        return None
    if not workspace_root:
        return _failure("continuity_workspace_missing", "任务连续性需要受信工作区")
    runtime = TaskContinuityRuntime(
        ledger_path(workspace_root),
        workspace=workspace_root,
        runtime_context=runtime_context,
        gate=gate,
    )
    return runtime.dispatch(
        employee_id, str(task or "").strip(), body, user_id=user_id, session_id=session_id
    )
