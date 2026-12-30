"""Stage approved tasks for background dispatch and recover expired executions."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any, cast

from xcagi_core import queue_recovery, queue_unsubmitted

from app.application.agent_orchestrator.artifact_attachment import ArtifactAttachmentMixin
from app.application.agent_orchestrator.run_lifecycle import (
    RunLifecycleMixin,
    requires_retry_reconciliation,
)
from app.application.agent_orchestrator.run_models import AgentRun, same_run_snapshot, utc_now_iso
from app.application.agent_orchestrator.runtime_context import merge_runtime_context
from app.application.agent_orchestrator.task_plan import UnifiedTaskPlanMixin
from app.domain.task_lifecycle.action_feedback import failure_classification
from app.domain.task_lifecycle.budget import apply_ai_budget_metadata

_DISPATCHABLE = frozenset({"queued", "running", "retrying"})
_WORKER_EXECUTION_FAILED = "worker_execution_failed"
_WORKER_LEASE_EXPIRED = "worker_lease_expired"
_NON_IDEMPOTENT_RECOVERY_BLOCKED = "non_idempotent_recovery_blocked"


def task_execution_context(run: AgentRun, step: Any) -> dict[str, Any]:
    task_context = run.metadata.get("task_context")
    task_context = task_context if isinstance(task_context, dict) else {}
    runtime = run.metadata.get("runtime_context")
    runtime = runtime if isinstance(runtime, dict) else {}
    tenant = str(runtime.get("tenant_id") or task_context.get("tenant_id") or "")
    tenant_part = f":{tenant}" if tenant else ""
    preview_part = ""
    if (step.tool_id, step.action) == ("elt_import", "preview"):
        from app.domain.task_lifecycle.agent_runtime_contract import (
            canonical_digest as canonical_hash,
        )

        preview_part = f":preview:{canonical_hash(step.params)}"
    operation_step_id = (
        (run.metadata.get("plan_revision") or {}).get("business_operation_step_ids") or {}
    ).get(step.step_id, step.step_id)
    return {
        "task_id": str(task_context.get("task_id") or ""),
        "task_attempt": int(task_context.get("attempt") or 1),
        "idempotency_key": f"agent:{run.run_id}{tenant_part}:{operation_step_id}{preview_part}",
        **(
            {"business_action_id": f"agent:{run.run_id}:{operation_step_id}"}
            if step.tool_id == "catalog_products_v1"
            and step.action in {"append_price", "correct_price"}
            else {}
        ),
    }


def _stage_dispatch(run: AgentRun, step_id: str, **actor: str) -> None:
    run.status = "queued"
    run.metadata["dispatch"] = {
        "state": "queued", "approved_step_id": step_id, **actor, "queued_at": utc_now_iso(),
    }


def apply_approved_step(
    run: AgentRun,
    step: Any,
    *,
    approved_by: str,
    runtime_context: dict[str, Any] | None = None,
    approval_claims: dict[str, Any] | None = None,
) -> None:
    """Apply an already validated approval without performing storage I/O."""
    from app.application.agent_orchestrator.approval_grant import (
        _params_hash,
        approval_receipt_claims,
    )

    updates = dict(runtime_context or {})
    # The chat card identifies the approval UI. Keep the original execution source.
    source = (run.metadata.get("runtime_context") or {}).get("source")
    if source == "xiaox_runtime" and updates.get("source") == "chat_approval_card":
        updates.pop("source")
    context = merge_runtime_context(run, updates)
    run.metadata["runtime_context"] = context
    receipt = run.metadata.get("approval_receipt")
    receipt = dict(receipt) if isinstance(receipt, dict) and receipt.get("step_id") == step.step_id else {}
    actor = str(approved_by or "")
    receipt.update(
        step_id=step.step_id,
        tool_id=step.tool_id,
        action=step.action,
        approved_by=actor,
        **approval_receipt_claims(run, step, claims=approval_claims),
    )
    run.metadata["approval_receipt"] = receipt
    apply_ai_budget_metadata(run, context)
    step.status = "pending"
    _stage_dispatch(run, step.step_id, approved_by=actor)
    run.error = ""
    identity = {"step_id": step.step_id, "node_id": step.node_id}
    run.add_event(
        "step.approved",
        f"步骤 {step.node_id} 已确认继续",
        {
            "task_id": str((run.metadata.get("task_context") or {}).get("task_id") or run.run_id),
            "params_sha256": _params_hash(step),
            "plan_sha256": str(run.metadata.get("plan_sha256") or ""),
            **identity,
            "tool_id": step.tool_id,
            "action": step.action,
            "approved_by": actor,
        },
    )
    run.add_event("task.queued", "任务已进入后台执行队列", {**identity, "approved_by": actor})


class BackgroundTaskExecutionMixin:
    if TYPE_CHECKING:
        _apply_requested_control: Any
        _execute_with_durable_lease: Any
        _find_waiting_step: Any
    _repo: Any

    def stage_clarification_answer(
        self,
        run_id: str,
        *,
        step_id: str,
        parameters: dict[str, Any],
        requested_by: str,
        queue: Any = None,
        parent_snapshot: AgentRun | None = None,
        expected_run: AgentRun | None = None,
        file_upload_id: str | None = None,
        owner_reply_evidence: dict[str, Any] | None = None,
    ) -> AgentRun | None:
        from app.application.agent_orchestrator.clarification import (
            apply_clarification_answer,
            validate_workbook_upload_answer,
        )

        run = self._repo.get(run_id)
        if run is None or (expected_run is not None and not same_run_snapshot(run, expected_run)):
            return None
        if str(requested_by or "") != run.user_id:
            return None
        previous = copy.deepcopy(run)
        if file_upload_id is not None:
            digest = validate_workbook_upload_answer(
                run, step_id=step_id, parameters=parameters, upload_id=file_upload_id
            )
            context = run.metadata["runtime_context"]
            context.setdefault("attachment_upload_ids", [file_upload_id])
            context.setdefault("_clarification_workbook_digests", {})[file_upload_id] = digest
        apply_clarification_answer(
            run, step_id=step_id, parameters=parameters, answered_by=requested_by
        )
        external_answer = owner_reply_evidence is not None
        run.metadata.pop("kellai_owner_question", None)
        run.metadata.pop("kellai_owner_reply_cursor", None)
        if owner_reply_evidence is not None:
            run.add_event("step.owner_reply_verified", "已核实主人对原提问的回复", owner_reply_evidence)
        _stage_dispatch(run, "", requested_by=str(requested_by))
        run.add_event("task.queued", "已补充信息，任务等待继续执行")
        if queue is not None:
            from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
            from app.application.agent_orchestrator.task_execution_repository import (
                InMemoryTaskExecutionRepository,
            )

            if isinstance(self._repo, InMemoryAgentRunRepository):
                if (
                    parent_snapshot is not None
                    or not isinstance(queue, InMemoryTaskExecutionRepository)
                    or not self._repo.save_if_unchanged(
                        run, previous, queue=queue, require_uncontrolled=external_answer
                    )
                ):
                    return None
                return self._repo.get(run_id)

            from app.application.agent_orchestrator.run_sql_repository import (
                SQLAlchemyAgentRunRepository,
            )
            from app.application.agent_orchestrator.task_execution_sql_repository import (
                SQLAlchemyTaskExecutionRepository,
            )
            from app.db.models.agent import AgentTaskExecutionRecord
            from app.domain.task_lifecycle.adapters import LEASED_STATES, execution_requeue_allowed

            if not isinstance(self._repo, SQLAlchemyAgentRunRepository) or not isinstance(
                queue, SQLAlchemyTaskExecutionRepository
            ):
                return None
            queue._ensure_schema()
            with self._repo.transaction() as db:
                with queue.transaction(read_only=True) as queue_db:
                    if db.get_bind() is not queue_db.get_bind():
                        return None
                execution = db.get(AgentTaskExecutionRecord, run_id, with_for_update=True)
                if execution is not None and (
                    execution.state in LEASED_STATES
                    or not execution_requeue_allowed(str(execution.state))
                ):
                    return None
                if parent_snapshot is not None and (
                    parent_snapshot.user_id != run.user_id
                    or (run.metadata.get("runtime_context") or {}).get("parent_run_id")
                    != parent_snapshot.run_id
                    or not self._repo.save_if_unchanged_in_session(
                        db, parent_snapshot, copy.deepcopy(parent_snapshot)
                    )
                ):
                    return None
                if not self._repo.save_if_unchanged_in_session(
                    db, run, previous, require_uncontrolled=external_answer
                ):
                    return None
                queue.enqueue_in_session(db, run, requested_by=requested_by)
        elif not self._repo.save_if_unchanged(run, previous, require_uncontrolled=external_answer):
            return None
        return cast("AgentRun", self._repo.get(run_id))

    def stage_approved_run(
        self,
        run_id: str,
        *,
        approved_by: str,
        approved_step_id: str,
        runtime_context: dict[str, Any] | None = None,
        authenticated_binding: dict[str, Any] | None = None,
        authenticated_actor_binding: dict[str, Any] | None = None,
        approval_claims: dict[str, Any] | None = None,
    ) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None:
            return None
        step = self._find_waiting_step(run, approved_step_id=approved_step_id)
        if step is None:
            # No approval was staged; do not write an old snapshot back.
            return cast("AgentRun | None", run)
        previous = copy.deepcopy(run)
        from app.application.agent_orchestrator.session_renewal import (
            renew_approval_session,
        )

        renew_approval_session(
            run,
            principal_id=approved_by,
            authenticated_binding=authenticated_binding,
            authenticated_actor_binding=authenticated_actor_binding,
        )
        apply_approved_step(
            run,
            step,
            approved_by=approved_by,
            runtime_context=runtime_context,
            approval_claims=approval_claims,
        )
        if not self._repo.save_if_unchanged(run, previous, require_uncontrolled=True):
            return None
        return cast("AgentRun | None", self._repo.get(run_id))

    def execute_dispatched_run(
        self,
        run_id: str,
        *,
        recovered: bool = False,
    ) -> AgentRun | None:
        run = getattr(self._repo, "get_for_execution", self._repo.get)(run_id)
        if run is None:
            return None
        previous = copy.deepcopy(run)
        if requires_retry_reconciliation(run):
            from app.application.agent_orchestrator.result_verification import verification_blocked

            if (
                recovered
                and verification_blocked(run)
                and run.status in _DISPATCHABLE
            ):
                run.status, run.error = "blocked", "原执行回执已保存，等待独立结果核验"
                run.metadata["execution"] = {
                    **(run.metadata.get("execution") or {}),
                    "state": "idle",
                    "finished_at": utc_now_iso(),
                }
                run.add_event("verification.recovery_parked", run.error)
                self._repo.save_if_unchanged(run, previous, require_uncontrolled=True)
                return cast("AgentRun | None", self._repo.get(run_id))
            return cast("AgentRun | None", run)
        if run.status not in _DISPATCHABLE:
            return cast("AgentRun | None", run)
        dispatch = run.metadata.get("dispatch")
        dispatch = dict(dispatch) if isinstance(dispatch, dict) else {}
        execution = run.metadata.get("execution")
        if not recovered and run.status in {"running", "retrying"} and (
            dispatch.get("state") == "running"
            or (isinstance(execution, dict) and execution.get("state") == "active")
        ):
            # A later caller can already see the winning dispatch CAS or the
            # synchronous executor's active lease. Only a takeover may re-enter.
            return cast("AgentRun", run)
        if recovered and not self._prepare_expired_execution_recovery(run):
            self._repo.save_if_unchanged(run, previous, require_uncontrolled=True)
            return cast("AgentRun | None", self._repo.get(run_id))
        if self._apply_requested_control(run):
            return cast("AgentRun | None", self._repo.get(run_id))
        from app.application.agent_runtime.verification_budget import (
            prepare_child_time,
            time_budget_write,
        )

        approved_step_id = str(dispatch.get("approved_step_id") or "")
        with time_budget_write(run.run_id):
            prepare_child_time(self._repo, run)
            dispatch.update({"state": "running", "started_at": utc_now_iso()})
            run.metadata["dispatch"] = dispatch
            run.status = "running"
            run.add_event(
                "task.dispatched",
                "后台工作线程开始执行任务",
                {"recovered": bool(recovered)},
            )
            staged = self._repo.save_if_unchanged(run, previous, require_uncontrolled=True)
        if not staged:
            # The original snapshot or a control command won the race. Never
            # start tools using the losing dispatch or its recovered steps.
            current = self._repo.get(run_id)
            if current is not None:
                self._apply_requested_control(current)
            return cast("AgentRun | None", self._repo.get(run_id))
        dispatch_started_at = dispatch["started_at"]
        self._execute_with_durable_lease(
            run,
            runtime_context=dict(run.metadata.get("runtime_context") or {}),
            approved_step_id=approved_step_id,
        )
        # Execution can yield to a competing control or another owner. Only
        # settle our own dispatch marker, on the latest persisted receipt.
        current = self._repo.get(run_id)
        if current is None:
            return None
        dispatch = current.metadata.get("dispatch") or {}
        if (
            dispatch.get("started_at") != dispatch_started_at
            or dispatch.get("state") != "running"
            or (current.metadata.get("execution") or {}).get("state") == "active"
        ):
            return cast("AgentRun", current)
        previous = copy.deepcopy(current)
        current.metadata["dispatch"] = {
            **dispatch,
            "state": str(current.status),
            "finished_at": utc_now_iso(),
        }
        self._repo.save_if_unchanged(current, previous)
        return cast("AgentRun | None", self._repo.get(run_id))

    def fail_dispatched_run(
        self, run_id: str, *, open_effects: bool = True, failure_kind: str = ""
    ) -> AgentRun | None:
        run = self._repo.get(run_id)
        if run is None or run.status not in _DISPATCHABLE:
            return cast("AgentRun | None", run)
        previous = copy.deepcopy(run)
        unsubmitted = queue_unsubmitted(run, open_effects, requires_retry_reconciliation)
        run.status = "failed" if unsubmitted else "blocked"
        run.error = _WORKER_EXECUTION_FAILED
        if isinstance(dispatch := run.metadata.get("dispatch"), dict):
            dispatch.update(state=run.status, finished_at=utc_now_iso())
        if not unsubmitted:
            recovery = run.metadata.get("recovery")
            run.metadata["recovery"] = {
                **(recovery if isinstance(recovery, dict) else {}),
                "state": "manual_reconciliation_required",
                "reason": _WORKER_EXECUTION_FAILED,
            }
            run.metadata["non_retryable"] = True
        failed = run.add_event(
            "task.worker_failed",
            "工作流执行器在工具启动前失败"
            if unsubmitted
            else "执行工作线程已退出，原业务结果待核对，禁止自动重放",
            {
                "error_code": _WORKER_EXECUTION_FAILED,
                "execution_state": "failed" if unsubmitted else "unknown",
                **failure_classification(failure_kind),
            },
        )
        run.metadata["worker_failure_event_id"] = failed.event_id
        self._repo.save_if_unchanged(run, previous)
        return cast("AgentRun | None", self._repo.get(run_id))

    def _prepare_expired_execution_recovery(self, run: AgentRun) -> bool:
        if requires_retry_reconciliation(run):
            return False
        from app.application.agent_orchestrator.elt_checkpoint_recovery import checkpoint_step
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        steps, expired, approved_elt = queue_recovery(run, checkpoint_step, get_tool_action_spec)
        if not steps:
            run.add_event("task.worker_recovered", "任务执行租约已恢复", {})
            return True
        ids = [step.step_id for step in steps]
        if expired is None:
            run.status, run.error = "blocked", _NON_IDEMPOTENT_RECOVERY_BLOCKED
            run.metadata["non_retryable"] = True
            run.metadata["recovery"] = {
                "state": "manual_reconciliation_required", "error_code": run.error, "step_ids": ids,
            }
            run.add_event(
                "task.recovery_blocked",
                "原步骤不满足当前低风险只读幂等恢复条件，已阻止自动重放",
                {"error_code": run.error, "step_ids": ids.copy()},
            )
            return False
        for step in steps:
            step.status, step.error = "pending", ""
        for call in expired:
            if call.status == "running":  # Shared references close only once.
                call.status, call.error = "failed", _WORKER_LEASE_EXPIRED
                call.finished_at = utc_now_iso()
                call.output = {"success": False, "error_code": _WORKER_LEASE_EXPIRED}
        run.status, run.error = "queued", ""
        run.add_event(
            "task.worker_recovered",
            "已重新领取原导入任务，核对文件回执" if approved_elt else "幂等任务从过期执行租约恢复",
            {"error_code": _WORKER_LEASE_EXPIRED, "step_ids": ids},
        )
        return True


class AgentOrchestratorTaskMixin(
    BackgroundTaskExecutionMixin,
    UnifiedTaskPlanMixin,
    RunLifecycleMixin,
    ArtifactAttachmentMixin,
):
    """Composed task lifecycle kept outside the legacy oversized orchestrator."""


__all__ = ["AgentOrchestratorTaskMixin", "task_execution_context"]
