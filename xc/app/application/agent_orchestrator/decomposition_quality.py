"""Read-only grading of the original SQL run and its existing independent reports.

This is a projection, not an executor, acceptance authority or semantic judge.
The host's goal verifier and result-verification contracts remain authoritative;
missing provenance is never repaired with a model's self-reported score.
"""

from __future__ import annotations

import copy
import logging
from datetime import datetime
from functools import cache
from typing import Any

from xcagi_core import decomposition_failures, decomposition_grade, decomposition_schedule

from app.application.agent_orchestrator.trace_observation import (
    TRACE_QUALITY_PROTOCOL,
    _dict,
    _goal_result,
    _plan_order,
    _request_identity,
    grade_trace,
    inspect_observation,
    original_goal_receipt_rows,
)
from app.domain.task_lifecycle.adapters import SUCCEEDED_STATES
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers
from app.utils.operational_errors import BOUNDARY_ERRORS

DECOMPOSITION_PROTOCOL = "xcagi.decomposition-quality.v1"
DECOMPOSITION_WEIGHTS = {
    "goal_coverage": 20, "business_correctness": 20,
    "granularity": 10, "dependencies": 10, "executability": 10,
    "parallel_efficiency": 5, "cost_efficiency": 5, "redecomposition": 5,
    "recovery": 5, "redundancy_control": 5, "permission_risk": 5,
}
_DECOMPOSITION_KEY = "decomposition_quality_contract"
_PLAN_HISTORY_KEY = "decomposition_plan_history"
_VETOES = (
    "permission_violation", "false_completion", "duplicate_business_side_effect", "critical_goal_omission",
)
_RESOURCES = (
    "model_calls", "tool_calls", "model_latency_ms", "model_cost_units",
    "repeated_call_candidates", "recovery_attempts",
)
logger = logging.getLogger(__name__)


def _decomposition_scope(run: Any) -> str:
    from app.application.agent_orchestrator.task_context import task_context_of

    context = _dict(run.metadata.get("runtime_context"))
    task = task_context_of(run)
    return canonical_digest(
        {
            "run_id": run.run_id,
            "owner": run.user_id,
            **{
                key: context.get(key)
                for key in ("tenant_id", "mod_id", "active_mod_id", "parent_task_id")
            },
            "authorized_mod_id": _dict(context.get("_mod_authorization")).get("mod_id"),
            **{key: task.get(key) for key in ("task_id", "parent_run_id", "root_run_id")},
        }
    )


def freeze_decomposition_rules(run: Any) -> dict:
    """Freeze the requested rubric in the existing run, never issue authority.

    Task-specific acceptance remains the original GoalContract. Neither a plan's
    advertised score nor its prose can replace that contract or the goal verifier.
    """
    if _DECOMPOSITION_KEY not in run.metadata:
        runtime = _dict(run.metadata.get("xiaox_runtime"))
        preflight_only = True
        if run.llm_calls or runtime.get("model_requests"):
            try:
                from app.application.agent_runtime.goal_admission import require_goal_inventory

                require_goal_inventory(run)
                job_id = run.metadata["runtime_goal_inventory_task"]["job_id"]
                preflight_only = all(
                    row.get("inventory_job_id") == job_id
                    for row in _dict(runtime.get("model_requests")).values()
                )
            except (ValueError, TypeError, KeyError):
                preflight_only = False
        if (
            not preflight_only
            or run.tool_calls
            or runtime.get("calls")
            or (run.final_output and run.status in SUCCEEDED_STATES)
            or any(event.event_type == "runtime.xiaox.started" for event in run.events)
            or any(
                step.attempt_count or step.status in {"running", "completed", "failed"}
                for step in run.steps
            )
        ):
            return {
                "protocol": DECOMPOSITION_PROTOCOL,
                "status": "BLOCKED",
                "reason": "cannot_freeze_rules_after_execution",
            }
        run.metadata[_DECOMPOSITION_KEY] = _decomposition_contract(run)
    return copy.deepcopy(run.metadata[_DECOMPOSITION_KEY])


def _decomposition_contract(run: Any) -> dict:
    rules = {
        "protocol": DECOMPOSITION_PROTOCOL,
        "weights": dict(DECOMPOSITION_WEIGHTS),
        "vetoes": list(_VETOES),
    }
    body = {
        **rules,
        "rule_set_sha256": canonical_digest(rules),
        "request_sha256": _request_identity(run),
        "scope_ref": _decomposition_scope(run),
        "task_acceptance": "original_goal_contract_and_independent_readback",
    }
    return {**body, "sha256": canonical_digest(body)}


def record_plan_quality(run: Any, plan: Any, tool_registry: dict | None = None) -> dict:
    """Record a preflight in the SQL event transaction without granting access or mutating the plan."""
    record, _ = _assess_plan(run, plan, tool_registry, executing=False)
    return copy.deepcopy(record)


def record_plan_preflight(run: Any, plan: Any, tool_registry: dict) -> str | None:
    """Record and return this execution's live verdict, never an earlier assessment."""
    return _assess_plan(run, plan, tool_registry, executing=True)[1]


def _assess_plan(run: Any, plan: Any, tool_registry: dict | None, *, executing: bool) -> tuple[dict, str | None]:
    from app.application.workflow.planning_graph_policy import validate_required_params
    from app.application.workflow.workflow_types import (
        plan_snapshot_fingerprint,
        plan_to_dict,
        validate_plan_graph,
    )

    contract = freeze_decomposition_rules(run)
    snapshot = plan_to_dict(plan)
    plan_digest = plan_snapshot_fingerprint(snapshot)
    graph_error = validate_plan_graph(plan)
    registry_digest = canonical_digest(tool_registry) if tool_registry is not None else None
    checks = {"structure": "FAIL" if graph_error else "PASS", "tool_inputs": "BLOCKED"}
    input_error = None
    if tool_registry is not None:
        target = plan if executing and not graph_error else copy.deepcopy(plan)
        input_error = validate_required_params(target, tool_registry)
        checks["tool_inputs"] = "FAIL" if input_error else "PASS"
    identity = {
        "plan_sha256": plan_digest,
        "snapshot_sha256": canonical_digest(snapshot),
        "registry_sha256": registry_digest,
        "rules_sha256": contract.get("sha256"),
        "scope_ref": _decomposition_scope(run),
        "checks": checks,
    }
    history = run.metadata.setdefault(_PLAN_HISTORY_KEY, [])
    if not isinstance(history, list):
        raise ValueError("decomposition plan history is not a list")
    if history and all(history[-1].get(key) == value for key, value in identity.items()):
        return history[-1], graph_error or input_error
    prior = history[-1] if history else {}
    revision = int(prior.get("plan_revision", 0)) + (prior.get("plan_sha256") != plan_digest)
    assessment_id = canonical_digest([run.run_id, identity, prior.get("sha256", "")])
    nodes = snapshot["nodes"]
    actions = {canonical_digest([n["tool_id"], n["action"], n["params"]]) for n in nodes}
    body = {
        "protocol": DECOMPOSITION_PROTOCOL,
        **identity,
        "assessment_id": assessment_id,
        "event_id": "evt_" + assessment_id[:32],
        "sequence": len(history) + 1,
        "plan_revision": revision,
        "previous_sha256": prior.get("sha256", ""),
        "plan": snapshot,
        "metrics": {
            "node_count": len(nodes),
            "declared_dependency_edges": sum(len(n["depends_on"]) for n in nodes),
            "repeated_action_candidates": len(nodes) - len(actions),
        },
        "preflight_status": max(checks.values(), key=("PASS", "BLOCKED", "FAIL").index),
        "semantic_status": "BLOCKED",
    }
    record = {**body, "sha256": canonical_digest(body)}
    run.add_event(
        "decomposition.quality.recorded",
        data={
            "assessment_sha256": record["sha256"],
            "plan_sha256": plan_digest,
            "plan_revision": revision,
            "preflight_status": record["preflight_status"],
        },
        event_id=record["event_id"],
    )
    history.append(record)
    return record, graph_error or input_error


def _plan_quality_history(run: Any) -> tuple[list[dict], bool]:
    from app.application.workflow.workflow_types import plan_fingerprint, plan_from_dict

    history = run.metadata.get(_PLAN_HISTORY_KEY) or []
    if not isinstance(history, list):
        return [], False
    events = {event.event_id: event for event in run.events}
    previous: dict = {}
    try:
        for sequence, row in enumerate(history, 1):
            snapshot = plan_from_dict(row["plan"])
            event = events.get(row["event_id"])
            if (
                snapshot is None
                or row["protocol"] != DECOMPOSITION_PROTOCOL
                or row["sequence"] != sequence
                or row["previous_sha256"] != previous.get("sha256", "")
                or row["plan_revision"]
                != int(previous.get("plan_revision", 0))
                + (previous.get("plan_sha256") != row["plan_sha256"])
                or row["plan_sha256"] != plan_fingerprint(snapshot)
                or row["snapshot_sha256"] != canonical_digest(row["plan"])
                or row["rules_sha256"] != _dict(run.metadata.get(_DECOMPOSITION_KEY)).get("sha256")
                or row["scope_ref"] != _decomposition_scope(run)
                or row["sha256"]
                != canonical_digest({k: v for k, v in row.items() if k != "sha256"})
                or event is None
                or event.event_type != "decomposition.quality.recorded"
                or event.data.get("assessment_sha256") != row["sha256"]
            ):
                return history, False
            previous = row
        current = plan_from_dict(run.metadata.get("plan"))
        if history and (current is None or plan_fingerprint(current) != history[-1]["plan_sha256"]):
            return history, False
    except (KeyError, TypeError, ValueError, AttributeError):
        return history, False
    return history, True


def _sdk_plan_facts(run: Any) -> dict:
    from app.application.agent_orchestrator.trace_observation import _digest

    history = run.metadata.get("decomposition_sdk_plan_history") or []
    events = {event.event_id: event for event in run.events}
    public_events = {
        event.event_id: index
        for index, event in enumerate(run.events)
        if event.event_type == "runtime.xiaox.turn.plan.updated"
    }
    keys = (
        "plan_version", "plan_digest", "payload_digest", "goal_digest", "constraints_digest",
        "thread_id", "turn_id", "generation", "host_attempt",
    )
    valid = isinstance(history, list)
    seen: set[str] = set()
    last_position = -1
    for row in history if valid else []:
        if not isinstance(row, dict):
            valid = False
            break
        event = events.get(row.get("event_id"))
        position = public_events.get(row.get("event_id"), -1)
        if (
            event is None
            or event.event_type != "runtime.xiaox.turn.plan.updated"
            or position <= last_position
            or row.get("event_id") in seen
            or any(row.get(key) != event.data.get(key) for key in keys)
            or _digest(row.get("plan")) != row.get("plan_digest")
        ):
            valid = False
            break
        seen.add(row["event_id"])
        last_position = position
    missing = len(set(public_events) - seen)
    return {
        "status": "FAIL" if not valid else "PASS" if history and not missing else "BLOCKED",
        "versions": len(history) if isinstance(history, list) else 0,
        "public_plan_events": len(public_events),
        "missing_snapshots": missing,
        "evidence_level": "FACT" if valid and history else "UNKNOWN",
        "scope": "sdk_public_plan_observations_not_executable_plan_graphs",
    }


def _failure_propagation(run: Any, verification: dict) -> list[dict]:
    """Project observed failure locations; graph reachability is not causality."""
    independent = {r["node_id"] for r in verification["steps"] if r.get("status") == "failed"}
    failed = independent | {step.node_id for step in run.steps if step.status == "failed"}
    if not failed:
        return []
    graph = {step.node_id: set(step.depends_on) for step in run.steps}
    digest = cache(canonical_digest)
    return [
        {
            "node_ref": digest(node),
            "stage": "verification" if node in independent else "execution",
            "observed_failure": True,
            "evidence_level": "FACT",
            "root_cause_status": "UNVERIFIED",
            "root_candidate": root,
            "affected_node_refs": sorted(map(digest, affected)),
            "propagation_basis": "declared_dependency_reachability_not_causal_proof",
        }
        for node, root, affected in decomposition_failures(graph, failed)
    ]


def _schedule_observation(run: Any, order: list[str] | None = None) -> dict:
    """Read actual step clocks; this is not proof of an optimal schedule."""
    unknown = {"status": "BLOCKED", "evidence_level": "UNKNOWN"}
    if order is None:
        order = _plan_order(run)
    if not order:
        return unknown
    intervals: dict[str, tuple[float, float]] = {}
    try:
        for step in run.steps:
            start, end = (
                datetime.fromisoformat(value.replace("Z", "+00:00"))
                for value in (step.started_at, step.finished_at)
            )
            if start.tzinfo is None or end.tzinfo is None or end < start:
                return unknown
            intervals[step.node_id] = (start.timestamp(), end.timestamp())
    except (AttributeError, ValueError, OverflowError):
        return unknown
    deps = {step.node_id: set(step.depends_on) for step in run.steps}
    makespan, path, peak = decomposition_schedule([(k, deps[k], *intervals[k]) for k in order])
    # Keep Python's float summation in declaration order and its exact rounding.
    return {
        "status": "PASS",
        "evidence_level": "FACT",
        "observed_work_ms": round(1000 * sum(end - start for start, end in intervals.values()), 3),
        "observed_makespan_ms": round(1000 * makespan, 3),
        "declared_data_dependency_path_ms": round(1000 * path, 3),
        "observed_peak_overlap": peak,
        "optimality_status": "BLOCKED",
        "limitations": "resource_capacity_control_edges_and_external_waits_not_measured",
    }


def _grade_decomposition(
    run: Any,
    rows: list[dict],
    goal: dict,
    verification: dict,
    observation: dict,
    metrics: dict,
) -> dict:
    """Apply the requested rubric to original facts without inventing scores.

    Unmeasured semantic or counterfactual dimensions stay unknown. Their weight
    is never redistributed, and a high confirmed subtotal cannot cancel a veto.
    """
    from app.domain.task_lifecycle.agent_runtime_contract import (
        goal_evidence_snapshot,
        valid_compensation_review,
    )

    contract = _dict(run.metadata.get(_DECOMPOSITION_KEY))
    rules_valid = contract == _decomposition_contract(run)
    history, history_valid = _plan_quality_history(run)
    last = history[-1] if history and history_valid else {}
    sdk = _sdk_plan_facts(run)
    review_report = _dict(run.metadata.get("runtime_goal_verification"))
    review = _dict(review_report.get("review"))
    goal_ref = str(review_report.get("report_digest") or "")
    incomplete = False
    inventory = goal.get("inventory_sha256")
    if goal["required"]:
        result = _dict(run.final_output.get("xiaox_result")) or run.final_output
        output = str(result.get("goal_response", result.get("output")) or "")
        try:
            snapshot = goal_evidence_snapshot(
                run.metadata["runtime_goal_contract"], rows, output, goal_answers(run)
            )
            incomplete = not goal["completed"] and valid_compensation_review(
                review, run.metadata["runtime_goal_contract"], snapshot, output
            )
        except (ValueError, TypeError, KeyError):
            incomplete = False
    order = _plan_order(run)
    checks = last.get("checks", {})
    denied = [
        canonical_digest(event.event_id) for event in run.events
        if event.event_type == "tool.permission_denied" and event.data.get("execution_started") is True
    ]
    duplicate = bool(metrics["duplicate_write_receipts"] or metrics["duplicate_child_receipts"])
    observed = bool(goal["completed"] and (not denied or not duplicate) and observation["status"] == "PASS")
    status, score, confirmed, grades, verdicts, coverage = decomposition_grade(
        list(DECOMPOSITION_WEIGHTS.items()),
        {
            "rules": rules_valid,
            "history": history_valid,
            "tampered": sdk["status"] == "FAIL" or (_DECOMPOSITION_KEY in run.metadata and not rules_valid),
            "complete": bool(goal["completed"]),
            "incomplete": bool(incomplete),
            "inventory": bool(inventory),
            "observed": observed,
            "denied": bool(denied),
            "succeeded": run.status in SUCCEEDED_STATES,
            "duplicate": duplicate,
            "omitted": bool(review.get("uncovered_sources")),
            "graph_error": order is None or checks.get("structure") == "FAIL",
            "checked": bool(last),
            "inputs_error": checks.get("tool_inputs") == "FAIL",
            "verified": bool(checks.get("tool_inputs") != "FAIL" and run.steps and verification["accepted"]),
        },
    )
    refs = {"plan": [last["sha256"]] if last else [], "goal": [goal_ref], "denied": denied, "": []}
    dimensions = {
        key: {
            "maximum": weight, "points": points, "status": result,
            "evidence_level": level, "evidence_refs": refs[source].copy(), "basis": basis,
        }
        for key, weight, points, result, level, source, basis in grades
    }
    reviewed = goal["completed"] or incomplete
    contributions = [
        {
            "goal_ref": canonical_digest(item["goal_id"]),
            "source_ref": canonical_digest(item["source_id"]),
            "status": item["status"],
            "evidence_refs": [canonical_digest(value) for value in item["evidence_ids"]],
            "evidence_level": "FACT" if item["status"] == "satisfied" else "INFERENCE",
            "mapping_evidence_level": "INFERENCE",
        }
        for item in ((review.get("goals") or []) if reviewed else [])
    ]
    body = {
        "protocol": DECOMPOSITION_PROTOCOL,
        "status": status,
        "rule_set_sha256": contract.get("rule_set_sha256"),
        "rules_sha256": contract.get("sha256"),
        "rules_status": "PASS" if rules_valid else "FAIL" if _DECOMPOSITION_KEY in run.metadata else "BLOCKED",
        "scope_ref": _decomposition_scope(run),
        "trace_ref": canonical_digest([(event.event_id, event.event_type) for event in run.events]),
        "goal_digest": _dict(run.metadata.get("runtime_goal_contract")).get("digest"),
        "plan_sha256": last.get("plan_sha256"),
        "plan_revision": last.get("plan_revision"),
        "plan_history_status": "FAIL" if not history_valid else "PASS" if history else "BLOCKED",
        "sdk_plan_observations": sdk,
        "schedule_observation": _schedule_observation(run, order or []),
        "dimensions": dimensions,
        "vetoes": dict(zip(_VETOES, verdicts, strict=True)),
        "score": score,
        # An empty Python sum is integer zero; this distinction is part of the digest.
        "confirmed_points": confirmed if any(row["evidence_level"] == "FACT"
                                               for row in dimensions.values()) else 0,
        "frozen_obligation_coverage": {
            "status": coverage,
            "inventory_sha256": inventory,
            "required": goal["required"],
            "verified": goal["verified"],
            "identity_evidence_level": "FACT" if inventory else "UNKNOWN",
            "semantic_evidence_level": "INFERENCE" if inventory else "UNKNOWN",
        },
        "goal_contributions": contributions,
        "listed_goal_verification": {
            "required": goal["required"],
            "verified": goal["verified"],
            "accepted": goal["completed"],
            "scope": "frozen_original_ids_and_host_answer_constraints"
            if inventory
            else "review_listed_goals_only",
            "evidence_level": "FACT" if reviewed else "UNKNOWN",
            "report_sha256": goal_ref if reviewed else None,
            "original_obligation_coverage": coverage,
            "reason": "original_model_sources_revalidated_and_frozen_ids_bound"
            if inventory
            else "original_contract_freezes_request_not_independent_atomic_obligations",
        },
        "failure_attribution": _failure_propagation(run, verification),
        "actual_resources": {key: metrics[key] for key in _RESOURCES},
        "adjustment_required": status == "FAIL",
        "counterfactual_status": "BLOCKED",
        "production_acceptance": False,
        "learning_eligible": False,
    }
    return {**body, "sha256": canonical_digest(body)}


def grade_decomposition(run: Any, *, trace: dict | None = None) -> dict:
    trace = grade_trace(run) if trace is None else trace
    from app.application.agent_orchestrator.result_verification import summarize_verification

    rows = original_goal_receipt_rows(run)
    goal = _goal_result(run, rows)
    verification = summarize_verification(run)
    observation = inspect_observation(run)
    return _grade_decomposition(run, rows, goal, verification, observation, trace["metrics"])


def observe_trace_quality(run: Any) -> dict:
    """Isolate diagnostics from the existing business commit and terminal state.

    Learning uses the strict grader and its source quarantine. This boundary is
    exclusively for observations: a broken projection must not make an executed
    action retryable or roll back its original SQL receipt.
    """
    try:
        trace = grade_trace(run)
        return {**trace, "decomposition_quality": grade_decomposition(run, trace=trace)}
    except BOUNDARY_ERRORS as exc:
        error_type = type(exc).__name__
        try:
            logger.error("Trace quality projection unavailable: %s", error_type)
        except BOUNDARY_ERRORS:
            # An unavailable telemetry sink cannot alter business state.
            pass
        body = {
            "protocol": TRACE_QUALITY_PROTOCOL,
            "scope": "quality_projection_unavailable",
            "status": "BLOCKED",
            "business_status": "BLOCKED",
            "process_score": None,
            "checks": {"projection_available": "BLOCKED"},
            "metrics": {},
            "error_type": error_type,
            "production_acceptance": False,
            "learning_eligible": False,
            "learning_blocker": "quality_projection_unavailable",
        }
        return {**body, "sha256": canonical_digest(body)}


def decomposition_feedback(run: Any) -> dict:
    """Bounded, text-free feedback for the existing SDK recovery decision.

    The observation neither creates an execution loop nor authorizes a retry.
    Repeated actions and graph reachability require semantic review; they are
    never presented as independently proven wasted work or causal root faults.
    """
    observed = observe_trace_quality(run)
    report = observed.get("decomposition_quality")
    common = {
        "semantic_review_required": True,
        "preserve_verified_effects": True,
        "execution_authority": False,
    }
    if not isinstance(report, dict):
        return {
            "protocol": DECOMPOSITION_PROTOCOL,
            "assessment_sha256": observed["sha256"],
            "status": "BLOCKED", "adjustment_required": False,
            "failed_dimensions": [], "vetoes": {}, "unknown_dimensions": list(DECOMPOSITION_WEIGHTS),
            "error_type": observed.get("error_type", "UnavailableProjection"),
            **common,
        }
    dimensions = report["dimensions"]
    return {
        "protocol": DECOMPOSITION_PROTOCOL,
        "assessment_sha256": report["sha256"],
        "status": report["status"],
        "adjustment_required": report["adjustment_required"],
        "failed_dimensions": [k for k, row in dimensions.items() if row["status"] == "FAIL"],
        "vetoes": {key: value for key, value in report["vetoes"].items() if value == "FAIL"},
        "unknown_dimensions": [k for k, row in dimensions.items() if row["status"] == "BLOCKED"],
        "observed_resources": report["actual_resources"],
        "observed_failures": [
            {**row, "affected_node_refs": row["affected_node_refs"][:16]}
            for row in report["failure_attribution"][:8]
        ],
        "plan_revision": report["plan_revision"],
        "sdk_plan_versions": report["sdk_plan_observations"]["versions"],
        "schedule_observation": report["schedule_observation"],
        **common,
    }
