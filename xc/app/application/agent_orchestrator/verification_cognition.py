"""Read back goal, child-task and observation identities from their existing owners."""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import select
from xcagi_core import (
    DELEGATION_WAIT,
    admission_invocation,
    employee_delegation_bound,
    employee_delegation_id,
    execution_scope_matches,
    plan_admission_receipt,
)

from app.application.agent_orchestrator.run_audit_scope import _result_scope
from app.application.agent_orchestrator.verification_readback import _report
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.path_io.json_records import canonical_digest as canonical_hash


def _owner(context, mod=None):
    return (
        str(context.get("user_id") or ""),
        str(context.get("tenant_id") or ""),
        str(mod or context.get("mod_id") or ""),
    )


def verified_plan_admission(step, output: dict, context: dict) -> bool:
    """Read back the admitted child independently of its eventual business effect."""
    if (step.tool_id, step.action) != ("enterprise_cognition", "plan") or not plan_admission_receipt(output):
        return False
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    try:
        _bound_actor(context)
        with _scope(context):
            parent = get_agent_run_repository().get(str(context.get("run_id") or ""))
            if (
                parent is None
                or _result_scope(parent) != _owner(context)
                or not any(admission_invocation(row, step) for row in parent.steps)
            ):
                return False
            goal = _goal(step.params.get("goal_id"), context)
            return (
                goal is not None and _plan(parent, step, output["data"], context, goal) is not None
            )
    except (PermissionError,) + RECOVERABLE_ERRORS:
        return False


def normalize_tool_execution_result(step, output: dict, context: dict) -> dict:
    """Apply the common result contract after checking this host admission kind."""
    from app.application.agent_orchestrator.result_verification import pending_execution_receipt
    from app.application.agent_orchestrator.verification_multitask import (
        verified_employee_admission,
    )
    from app.domain.task_lifecycle.results import (
        execution_result_outcome_unknown,
        execution_result_wait_reason,
        normalize_execution_result,
    )

    if execution_result_outcome_unknown(output, include_execution=True):
        return dict(output, success=False, outcome="unknown", retryable=False, reconciliation_required=True)
    if verified_employee_admission(step, output, context):
        return output
    # Only scoped readback admits a plan receipt, regardless of its action.
    if (step.tool_id, step.action) == ("enterprise_cognition", "plan") or plan_admission_receipt(output):
        if verified_plan_admission(step, output, context):
            return output
        normalized = normalize_execution_result(output)
        if output.get("success") is True:
            return {**normalized, "success": False, "retryable": False}
        return normalized
    if (
        pending_execution_receipt(output, include_blocked=True)
        or execution_result_wait_reason(output)
        or _original_employee_delegation(step, output, context)
    ):
        return {**output, "success": False, "retryable": False}
    return normalize_execution_result(output)


def _original_employee_delegation(step, output: dict, context: dict) -> bool:
    """Keep a known admin child wait only after reading its original host binding."""
    from app.application.agent_orchestrator.run_audit_scope import (
        attach_child_result,
        project_child_results,
    )
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.domain.task_lifecycle.results import StepOutputs
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    if (step.tool_id, step.action) != ("employee", "execute") or context.get("source") != "admin_employee_execute":
        return False
    child_id = employee_delegation_id(output, StepOutputs)
    if child_id is None:
        return False
    try:
        _bound_actor(context)
        repository = get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            return False
        parent = repository.get(str(context.get("run_id") or ""))
        child = repository.get(child_id)
        mod = (context.get("_mod_authorization") or {}).get("mod_id")
        if (
            parent is None
            or child is None
            or _result_scope(parent) != _owner(context, mod)
            or not employee_delegation_bound(parent, child, step, context.get("task_id"))
            or not attach_child_result(parent, child)
        ):
            return False
        observed = project_child_results(parent, repository.get).get(child.run_id) or {}
        return observed.get("execution_state") in DELEGATION_WAIT
    except (PermissionError,) + RECOVERABLE_ERRORS:
        return False


@contextmanager
def _scope(context):
    from app.infrastructure.auth.agent_mod_scope import agent_mod_execution_scope
    from app.infrastructure.tenant_scope import owned_tenant_scope
    from app.request_active_mod_ctx import without_request_active_mod

    with (
        without_request_active_mod(),
        owned_tenant_scope(int(context["tenant_id"])),
        agent_mod_execution_scope(context.get("_mod_authorization")),
    ):
        yield


def _goal(goal_id, context):
    from app.application.enterprise_cognition.goals import _decode_goal
    from app.db import HostSessionLocal
    from app.db.models.enterprise_goal import EnterpriseGoalBinding
    from app.domain.enterprise_cognition.catalog import definition_for
    from app.infrastructure.auth.enterprise_scope import SourceScope
    from app.infrastructure.enterprise_cognition_sources import AuthorityReader

    scope = SourceScope(
        int(context["tenant_id"]), str(context["user_id"]), str(context.get("mod_id") or "")
    )
    with HostSessionLocal() as db:
        record = db.scalar(
            select(EnterpriseGoalBinding).where(
                EnterpriseGoalBinding.tenant_id == scope.tenant_id,
                EnterpriseGoalBinding.actor_id == scope.actor_id,
                EnterpriseGoalBinding.mod_id == scope.mod_id,
                EnterpriseGoalBinding.goal_id == goal_id,
            )
        )
        if record is None:
            return None
        goal = _decode_goal(record)
        reader, definition = AuthorityReader(), definition_for(goal["entity_type"])
        reader.authorize(scope, definition)
        return goal if reader.visible(db, definition, scope, goal["entity_id"]) else None


def _plan(run, step, data, context, goal):
    from app.application.agent_orchestrator.business_harness import harness_event_context
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.domain.enterprise_cognition.contracts import PlanRequest
    from app.domain.enterprise_cognition.goals import plan_identity

    repository = get_agent_run_repository()
    params = PlanRequest.model_validate(step.params)
    parent_task = (run.metadata.get("task_context") or {}).get("task_id") or context.get("task_id")
    task_id, expected = plan_identity(
        goal,
        params.request_id,
        params.message,
        {"parent_run_id": run.run_id, "parent_task_id": parent_task},
        params.prior_outcome_run_id,
        params.ai_cost_budget_units,
    )
    task = repository.get_task(
        user_id=str(context["user_id"]), tenant_id=str(context["tenant_id"]), task_id=task_id
    )
    child = repository.get(task.active_run_id) if task else None
    scope = _owner(context)
    if child is None or child.run_id == run.run_id or _result_scope(child) != scope:
        return None
    runtime = child.metadata.get("runtime_context") or {}
    binding = runtime.get("enterprise_cognition") or {}
    if params.ai_cost_budget_units is not None:
        budget = child.metadata.get("ai_cost_budget_units")
        if type(budget) is not int or not 0 <= budget <= params.ai_cost_budget_units:
            return None
    prior = None
    if params.prior_outcome_run_id is not None:
        from app.application.enterprise_cognition.outcomes import decision_feedback

        prior = decision_feedback(repository.get(params.prior_outcome_run_id), goal)
    if canonical_hash(binding.get("prior_outcome")) != canonical_hash(prior):
        return None
    historical_approval = data.get("status") == "waiting_user" and any(
        event.event_type in {"task.approval_required", "step.waiting_user"}
        and event.run_id == child.run_id
        for event in child.events
    )
    dynamic = child.metadata.get("runtime_type") == "xiaox"
    if dynamic:
        from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal

        if child.metadata.get("runtime_goal_contract") is not None:
            try:
                validate_runtime_goal(child)
            except ValueError:
                return None
        constraints = runtime.get("_runtime_goal_constraints") or {}
        if (
            child.intent != "xiaox.runtime"
            or child.message != params.message
            or child.metadata.get("runtime_task_id") != task_id
            or constraints.get("goal_binding_sha256") != goal["binding_sha256"]
            or constraints.get("request_sha256") != expected
            or constraints.get("requires_approval") is not True
            or not any(event.event_type == "runtime.queued" for event in child.events)
        ):
            return None
        historical_approval = historical_approval or data.get("status") == "queued"
    if (
        binding.get("goal") != goal
        or binding.get("request_sha256") != expected
        or (not dynamic and child.metadata.get("task_request_fingerprint") != expected)
        or runtime.get("parent_run_id") != run.run_id
        or runtime.get("parent_task_id") != parent_task
        or (child.metadata.get("task_context") or {}).get("task_id") != task_id
        or (
            not dynamic
            and ((child.metadata.get("plan") or {}).get("metadata") or {}).get(
                "enterprise_cognition"
            )
            != binding
        )
        or data != {**harness_event_context(child), "status": data.get("status")}
        or (data.get("status") != child.status and not historical_approval)
    ):
        return None
    return {
        "task_id": task_id,
        "run_id": child.run_id,
        "request_sha256": expected,
        "current_child_status": child.status,
        "admission_verified": True,
        "business_execution_verified": False,
    }


def _observation(step, data, context):
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_task_context import scoped_personal_memory_id
    from app.application.enterprise_cognition.outcomes import (
        _execution_evidence,
        _frozen,
        _time,
        skipped_memory_receipt,
    )
    from app.application.memory_v2_facade import get_user_memory_service

    original = get_agent_run_repository().get(step.params["run_id"])
    scope = _owner(context)
    if original is None or _result_scope(original) != scope:
        return None
    binding = (original.metadata.get("runtime_context") or {}).get("enterprise_cognition") or {}
    goal = _goal((binding.get("goal") or {}).get("goal_id"), context)
    if goal is None or goal != binding.get("goal"):
        return None
    observed = _frozen(original, goal)
    if not observed or any(data.get(key) != value for key, value in observed.items()):
        return None
    _execution_evidence(original, _time(binding.get("bound_at")))
    evidence = {
        "run_id": original.run_id,
        "observation_id": observed["observation_id"],
        "attribution": "not_inferred",
    }
    if data.get("memory_status") == "skipped":
        if canonical_hash(data) == canonical_hash(skipped_memory_receipt(original, observed)):
            return {**evidence, "memory_status": "skipped"}
        return None
    owner = scoped_personal_memory_id(
        {"tenant_id": scope[1], "actor_id": scope[0], "mod_id": scope[2]}
    )
    candidate = next(
        (
            row
            for row in get_user_memory_service().list_memories(owner)
            if row.get("memory_id") == data.get("memory_id")
        ),
        None,
    )
    if candidate is None:
        return None
    revisions = [candidate, *(entry.get("previous") or {} for entry in candidate.get("history", []))]
    if not any(
        row.get("key") == "enterprise_outcome:" + observed["observation_id"]
        and row.get("value") == observed
        and row.get("status") == data.get("memory_status")
        for row in revisions
    ):
        return None
    return {**evidence, "memory_id": candidate["memory_id"], "memory_status": candidate["status"]}


def verify_cognition_result(run, step, output: dict, context: dict) -> dict:
    data = output.get("data")
    if not isinstance(data, dict):
        return _report(
            "inconclusive", "enterprise_receipt_identity_missing", "enterprise_authority"
        )
    if step.action == "query":
        # The read-only contract can verify the projection schema, not the underlying fact.
        return _report("inconclusive", "result_verifier_unavailable", "host_registry")
    with _scope(context):
        evidence = None
        if step.action == "evaluate":
            evidence = _observation(step, data, context)
        else:
            goal = _goal(step.params.get("goal_id"), context)
            if goal is not None and step.action == "plan" and plan_admission_receipt(output):
                evidence = _plan(run, step, data, context, goal)
            elif goal is not None:
                from app.domain.enterprise_cognition.goal_contract import GoalDefinition

                expected = GoalDefinition.model_validate(step.params).model_dump(mode="json")
                if data == goal and all(goal.get(key) == value for key, value in expected.items()):
                    evidence = {
                        "goal_id": goal["goal_id"],
                        "binding_sha256": goal["binding_sha256"],
                    }
        if evidence is None:
            return _report("inconclusive", "enterprise_authority_mismatch", "enterprise_authority")
        return _report("verified", "result_verified", "enterprise_authority", **evidence)


def verify_super_employee_completion(run, step, call, output, context):
    """Read the fixed host profile's contracted SQL child and original outbox proof."""
    from app.application.agent_orchestrator.result_verification import latest_step_call
    from app.application.agent_orchestrator.run_audit_scope import (
        contracted_child_identity,
        project_child_results,
    )
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.verification_readback import _scope_matches
    from app.application.super_employee import profiles
    from app.application.super_employee.canonical import _OPTIONS, execution_denial
    from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

    employee = step.params.get("employee_id")
    tools = (profiles.CODEX_PROFILE, profiles.CLAUDE_PROFILE, profiles.CURSOR_PROFILE, profiles.TRAE_PROFILE)
    profile = next((item for item in tools if item.employee_id == employee), None)
    if (step.tool_id, step.action) != ("employee", "execute") or profile is None:
        return None
    source = "super_employee_run"
    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository) or execution_denial(context):
        return _report("inconclusive", "result_read_permission_unavailable", source)
    parent = repository.get(run.run_id)
    if parent is None:
        return _report("inconclusive", "employee_original_run_unavailable", source)
    original = next((row for row in parent.steps if row.step_id == step.step_id), None)
    saved_call = latest_step_call(parent, original) if original is not None else None
    if (
        original is None
        or saved_call is None
        or not _scope_matches(parent, step, call, context)
        or not admission_invocation(original, step, (saved_call, call, output, canonical_hash))
    ):
        return _report("failed", "employee_original_call_changed", source)
    children = []
    for identity in parent.metadata.get("child_results") or {}:
        child = repository.get(identity)
        saved = child.metadata.get("runtime_context") or {} if child else {}
        if (
            saved.get("parent_run_id") == parent.run_id
            and saved.get("node_id") == step.node_id
            and saved.get("step_id") == step.step_id
            and saved.get("employee_id") == employee
        ):
            children.append(child)
    if len(children) != 1:
        return _report("inconclusive", "employee_original_run_unavailable", source)
    child = children[0]
    try:
        contract = contracted_child_identity(parent, child)
    except (ValueError, SubtaskContractError):
        return _report("failed", "employee_assignment_contract_changed", source)
    saved = child.metadata.get("runtime_context") or {}
    data = output.get("data") or {}
    payload = step.params.get("input") or {}
    overrides = (
        "group_id", "group_name", "work_order_id", "original_task",
        "assigned_task", "assignment_focus", "branch", "branch_context",
    )
    options = {**context, **{key: payload[key] for key in overrides if key in payload}}
    options.update(mode="task", source="mobile_ai_group" if payload.get("group_id") else "employee_runtime")
    options = {key: options[key] for key in _OPTIONS if options.get(key) is not None}
    if (
        not isinstance(data, dict)
        or data.get("agent_run_id") != child.run_id
        or data.get("task_id") != contract.task_id
        or data.get("employee_id") != employee
        or child.message != step.params.get("task")
        or saved.get("run_id") != run.run_id
        or not execution_scope_matches(
            saved,
            {key: context.get(key) for key in (
                "_actor_authorization", "_mod_authorization", "_credential_authorization",
                "mod_id", "active_mod_id", "session_id", "conversation_id",
            )},
        )
        or len(child.steps) != 1
        or (child.steps[0].tool_id, child.steps[0].action) != ("super_employee", "execute")
        or child.steps[0].params.get("tool") != profile.tool_name
        or child.steps[0].params.get("message") != step.params.get("task")
        or child.steps[0].params.get("request_id")
        != canonical_hash([run.run_id, step.node_id, employee])
        or child.steps[0].params.get("options") != options
        or child.metadata.get("plan_sha256") != canonical_hash(child.metadata.get("plan"))
    ):
        return _report("failed", "employee_original_scope_changed", source)
    assignment = ((parent.metadata.get("plan") or {}).get("metadata") or {}).get(
        "assignment_contracts"
    ) or {}
    identity = {
        "task_id": contract.task_id,
        "child_run_id": child.run_id,
        "parent_run_id": run.run_id,
        "employee_id": employee,
        "assignment_task_id": step.node_id if step.node_id in assignment else "",
    }
    results = project_child_results(parent, repository.get, require_verified_completion=True)
    projected = results.get(child.run_id) or {}
    if (
        projected.get("execution_state") == "waiting_approval"
        and not child.tool_calls
        and all(row.status in {"pending", "waiting_user"} for row in child.steps)
    ):
        return _report(
            "verified",
            "result_verified",
            source,
            **identity,
            scope="task_admission",
            admission_verified=True,
            business_effect_verified=False,
            current_child_status="waiting_approval",
        )
    if projected.get("execution_receipt_verified") is not True or child.status != "completed":
        return _report("inconclusive", "employee_original_receipt_unverified", source)
    # An external receipt never proves delivery or permits a second attempt.
    return _report(
        "inconclusive",
        "external_receipt_only",
        source,
        **identity,
        scope="external_tool_receipt",
        external_receipt_verified=True,
        business_effect_verified=False,
        current_child_status="completed",
    )
