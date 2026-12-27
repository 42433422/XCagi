"""Original SQL outcomes propose NeuroBus reflections. They cannot promote or finish a goal."""

from __future__ import annotations

import copy
import logging
import re
from datetime import datetime
from typing import Any, get_args

from xcagi_core import paired_delta, plan_calibration, plan_forecast

from app.application.agent_orchestrator.plan_revision import frozen_verified_results, goal_digest
from app.application.agent_orchestrator.result_verification import (
    _accepted_report_valid,
    _binding_valid,
    summarize_verification,
)
from app.application.agent_orchestrator.run_models import AgentRun, active_plan_steps
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    validate_goal_contract,
)
from app.domain.task_lifecycle.plan_selection import CandidatePlan
from app.domain.task_lifecycle.results import (
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

_FORECAST_SOURCES = {"model", "measured", "simulated", "host", "historical"}
_STRATEGIES = frozenset(get_args(CandidatePlan.model_fields["strategy"].annotation))
_HISTORY_CONTEXT_KEYS = ("model_version", "environment_version", "budget_digest", "judge_version")
_CONTEXT_KEYS = (*_HISTORY_CONTEXT_KEYS, "dataset_digest")
_SUCCESS_SCOPE = "verified_selected_revision_effects"
_COST_SCOPE = "selected_revision_tool_calls"
_DURATION_SCOPE = "selected_revision_call_makespan"
_MAX_HISTORY = 32
logger = logging.getLogger(__name__)


class SelectionFeedbackBlocked(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _scope(run: AgentRun) -> tuple[str, str, str]:
    return str(run.user_id), tenant_id_of_run(run), mod_id_of_run(run)


def _context_key(context, keys):
    values = tuple(context.get(k) for k in keys)
    return values if all(isinstance(v, str) and v for v in values) else None


def _evidence_mapping(value: Any) -> dict[str, Any]:
    """Reject malformed evidence before it can interrupt a terminal save."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SelectionFeedbackBlocked("selection_evidence_invalid")
    return value


def goal_comparison_digest(contract: dict[str, Any]) -> str:
    """Compare frozen business goals across runs without discarding their scope."""
    return _comparison(validate_goal_contract(contract))


def _comparison(original):
    instance = {"run_id", "parent_run_id", "parent_task_id", "root_run_id"}
    instance.update({"session_id", "conversation_id"})
    scope = {k: v for k, v in original["scope"].items() if k not in instance}
    return canonical_digest(
        {"protocol": original["protocol"], "request": original["request"], "scope": scope}
    )


def _selected(rows, candidate):
    matches = [r for r in rows if isinstance(r, dict) and r.get("candidate_id") == candidate]
    return matches[0] if len(matches) == 1 else None


def _selection(run: AgentRun) -> tuple[dict, dict, dict]:
    state = run.metadata.get("plan_selection")
    if not isinstance(state, dict) or state.get("schema") != "plan_selection.v1":
        raise SelectionFeedbackBlocked("selection_evidence_missing")
    try:
        digest = canonical_digest({k: v for k, v in state.items() if k != "record_digest"})
    except (ValueError, TypeError, OverflowError) as exc:
        raise SelectionFeedbackBlocked("selection_record_invalid") from exc
    if state.get("record_digest") != digest:
        raise SelectionFeedbackBlocked("selection_record_changed")
    if (state.get("owner_id"), state.get("tenant_id"), state.get("mod_id")) != _scope(run):
        raise SelectionFeedbackBlocked("selection_scope_changed")
    if state.get("run_id") != run.run_id or state.get("child_goal_digest") != goal_digest(run):
        raise SelectionFeedbackBlocked("selection_goal_changed")
    required = ("decision_id", "context_digest", "candidate_set_digest", "original_goal_digest")
    if _context_key(state, required) is None:
        raise SelectionFeedbackBlocked("selection_identity_missing")
    try:
        original_goal = validate_goal_contract(state.get("original_goal_contract"))
        comparison = _comparison(original_goal)
    except (ValueError, TypeError, KeyError) as exc:
        raise SelectionFeedbackBlocked("selection_parent_goal_invalid") from exc
    if (
        original_goal["digest"] != state["original_goal_digest"]
        or comparison != state.get("goal_comparison_digest")
        or original_goal["scope"].get("owner_id") != run.user_id
        or str(original_goal["scope"].get("tenant_id") or "") != tenant_id_of_run(run)
        or original_goal["scope"].get("run_id") != state.get("parent_run_id")
    ):
        raise SelectionFeedbackBlocked("selection_parent_goal_changed")
    revision = _evidence_mapping(run.metadata.get("plan_revision"))
    version, history = state.get("activated_version"), revision.get("history") or []
    if (
        type(version) is not int
        or version <= 0
        or version != revision.get("version")
        or not isinstance(history, list)
        or len(history) != version
        or not isinstance(history[-1], dict)
        or history[-1].get("version") != version
        or state.get("selected_revision_digest") != canonical_digest(history[-1].get("proposal"))
    ):
        raise SelectionFeedbackBlocked("selection_version_changed")
    rows = state.get("evaluations")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise SelectionFeedbackBlocked("selection_evaluation_missing")
    candidate = state.get("selected_candidate_id")
    selected = _selected(rows, candidate)
    if selected is None or not candidate:
        raise SelectionFeedbackBlocked("selection_evaluation_ambiguous")
    baseline = state.get("baseline_call_ids")
    if (
        not isinstance(baseline, list)
        or any(not isinstance(item, str) for item in baseline)
        or len(set(baseline)) != len(baseline)
    ):
        raise SelectionFeedbackBlocked("selection_baseline_missing")
    forecasts = _evidence_mapping(state.get("forecasts"))
    return state, {**selected, "predictions": copy.deepcopy(forecasts.get(candidate))}, history[-1]


def _call_makespan(calls: list[Any]) -> float | None:
    if not calls:
        return None
    try:
        spans = [
            (datetime.fromisoformat(c.started_at), datetime.fromisoformat(c.finished_at))
            for c in calls
        ]
        if any(start.tzinfo is None or end.tzinfo is None or end < start for start, end in spans):
            return None
        starts, ends = zip(*spans, strict=True)
        return round((max(ends) - min(starts)).total_seconds() * 1000, 3)
    except (ValueError, TypeError, OverflowError):
        return None


def selection_outcome(run: AgentRun) -> dict[str, Any]:
    """Recompute a local outcome; unknown, waiting and preserved work stay unlabeled."""
    state, evaluation, revision = _selection(run)
    candidates = _evidence_mapping(state.get("candidate_set")).get("candidates") or []
    selected = _selected(candidates, state["selected_candidate_id"])
    strategy = selected.get("strategy") if selected else None
    fingerprint = evaluation.get("fingerprint")
    proposal = _evidence_mapping(revision.get("proposal"))
    replacements = _evidence_mapping(proposal.get("replacements"))
    node_ids = {item for group in replacements.values() for item in group}
    preserved = set(state["baseline_call_ids"])
    for row in (run.metadata.get("plan_revision") or {}).get("history") or []:
        failure = _evidence_mapping(_evidence_mapping(row).get("local_failure"))
        preserved.update(
            item.get("call_id")
            for item in failure.get("preserved_results") or []
            if isinstance(item, dict)
        )
    calls = [c for c in run.tool_calls if c.node_id in node_ids and c.call_id not in preserved]
    identities = {call.call_id for call in calls}
    if len(identities) != len(calls):
        raise SelectionFeedbackBlocked("selection_duplicate_receipts")
    report = summarize_verification(run)
    verified = [item for item in frozen_verified_results(run) if item["call_id"] in identities]
    contract_reads = []
    active = active_plan_steps(run)
    latest = {call.step_id: call for call in run.tool_calls}
    for step in active:
        call = latest.get(step.step_id)
        if (
            step.status == "completed"
            and call is not None
            and call.call_id in identities
            and call.status == "completed"
            and (call.metadata.get("verification_contract") or {}).get("read_only") is True
            and (call.metadata.get("verification") or {}).get("status") == "not_required"
            and not execution_result_error(call.output)
            and not execution_result_outcome_unknown(call.output, include_execution=True)
            and _accepted_report_valid(run, step, call)
        ):
            contract_reads.append(call)
    unknown = any(
        call.status == "running"
        or execution_result_outcome_unknown(call.output, include_execution=True)
        for call in run.tool_calls
    )
    success: bool | None = None
    reason = "selection_result_unverified"
    if unknown:
        reason = "selection_outcome_unknown"
    elif run.status not in {"completed", "failed"}:
        reason = "selection_outcome_pending"
    elif not calls or not node_ids:
        reason = "selection_new_effect_missing"
    elif (
        run.status == "completed"
        and report.get("accepted") is True
        and verified
        and node_ids
        <= ({item["node_id"] for item in verified} | {call.node_id for call in contract_reads})
    ):
        success, reason = True, ""
    elif run.status == "failed":
        steps = {step.step_id: step for step in active if step.status == "failed"}
        for call in calls:
            found_step = steps.get(call.step_id)
            if (
                found_step is not None
                and latest.get(call.step_id) is call
                and call.status == "failed"
                and execution_result_proven_not_executed(call.output)
                and _binding_valid(
                    run,
                    found_step,
                    call,
                    run.metadata.get("runtime_context") or {},
                    call.metadata.get("verification_contract"),
                )
            ):
                success, reason = False, ""
                break
    charges = [plan_forecast(c.cost_units, None, False)[0] for c in calls] if not unknown else []
    cost = sum(charges) if charges and None not in charges else None
    duration = _call_makespan(calls) if not unknown else None
    forecasts = _evidence_mapping(evaluation.get("predictions"))
    predictions, errors = {}, {}
    for key, scope, actual, metric in (
        ("success_probability", _SUCCESS_SCOPE, success, "brier_score"),
        ("cost_units", _COST_SCOPE, cost, "cost_error_units"),
        ("duration_ms", _DURATION_SCOPE, duration, "duration_error_ms"),
    ):
        raw = forecasts.get(key)
        row = raw if isinstance(raw, dict) else {"scope": scope}
        origin = row.get("source", "unknown")
        value = (
            row.get("value") if origin in _FORECAST_SOURCES and row.get("scope") == scope else None
        )
        value, errors[metric] = plan_forecast(value, actual, key == "success_probability")
        predictions[key] = {"value": value, "source": origin, "scope": row.get("scope")}
    source = {
        "schema": "plan_selection_outcome.v1",
        "run_id": run.run_id,
        "owner_id": str(run.user_id),
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
        "decision_id": state["decision_id"],
        "candidate_set_digest": state["candidate_set_digest"],
        "context_digest": state["context_digest"],
        "original_goal_digest": state["original_goal_digest"],
        "goal_comparison_digest": state["goal_comparison_digest"],
        "child_goal_digest": state["child_goal_digest"],
        "plan_version": state["activated_version"],
        "selected_candidate_id": state["selected_candidate_id"],
        "selected_strategy": strategy if strategy in _STRATEGIES else None,
        "plan_fingerprint": fingerprint
        if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        else None,
        "policy_version": state.get("policy_version"),
        "evaluation_context": copy.deepcopy(_evidence_mapping(state.get("evaluation_context"))),
        "success": success,
        "success_scope": _SUCCESS_SCOPE,
        "blocked_reason": reason,
        "original_goal_completion": "unknown",
        "cost_units": cost,
        "cost_scope": _COST_SCOPE,
        "duration_ms": duration,
        "duration_scope": _DURATION_SCOPE,
        "predictions": predictions,
        "verified_call_ids": sorted(item["call_id"] for item in verified),
        "contract_verified_read_call_ids": sorted(call.call_id for call in contract_reads),
        "observed_call_ids": sorted(identities),
        "receipt_digest": canonical_digest(
            [call.to_dict() for call in sorted(calls, key=lambda c: c.call_id)]
        ),
        **errors,
    }
    return {**source, "observation_id": canonical_digest(source)}


def calibrate_selection_outcomes(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Brier/reliability summaries, without relabeling missing outcomes or training."""
    if len(rows) > 256:
        raise SelectionFeedbackBlocked("selection_calibration_window_exceeded")
    unique: dict[str, dict] = {}
    for row in rows:
        identity = row.get("observation_id")
        if not isinstance(identity, str) or not identity:
            raise SelectionFeedbackBlocked("selection_observation_changed")
        if identity != canonical_digest({k: v for k, v in row.items() if k != "observation_id"}):
            raise SelectionFeedbackBlocked("selection_observation_changed")
        key = row.get("decision_id")
        if not isinstance(key, str) or not key:
            raise SelectionFeedbackBlocked("selection_observation_identity_missing")
        if key in unique and unique[key] != row:
            raise SelectionFeedbackBlocked("selection_conflicting_observation")
        unique[key] = row
    samples = [
        (r["success"], (r.get("predictions", {}).get("success_probability") or {}).get("value"))
        for r in unique.values()
        if type(r.get("success")) is bool
    ]
    predicted, rate, brier, bins = plan_calibration(samples)
    return {
        "observations": len(unique),
        "labeled": len(samples),
        "unknown": len(unique) - len(samples),
        "predicted": predicted,
        "success_rate": rate,
        "brier_score": brier,
        "bins": bins,
        "scope": _SUCCESS_SCOPE,
        "status": "observational",
        "policy_updated": False,
    }


def selection_history(
    repository: Any, run: AgentRun, *, limit: int = _MAX_HISTORY
) -> dict[str, Any]:
    """Inspect a bounded SQL window, then filter exact authority and context."""
    if type(limit) is not int or not 1 <= limit <= _MAX_HISTORY:
        raise SelectionFeedbackBlocked("selection_history_limit_invalid")
    state = run.metadata.get("plan_selection") or {}
    keys = _HISTORY_CONTEXT_KEYS
    context = state.get("evaluation_context") or {}
    if not isinstance(state.get("goal_comparison_digest"), str) or not _context_key(context, keys):
        return {
            "status": "BLOCKED",
            "blocked_reason": "selection_context_incomplete",
            "outcomes": [],
            "calibration": calibrate_selection_outcomes([]),
        }
    rows = []
    # Bound the owner window before applying tenant and context filters.
    scope = _scope(run)
    for previous in repository.list_recent(user_id=run.user_id, limit=limit):
        if previous.run_id == run.run_id or _scope(previous) != scope:
            continue
        try:
            outcome = selection_outcome(previous)
        except (SelectionFeedbackBlocked, ValueError, TypeError, KeyError):
            continue
        if (
            outcome["goal_comparison_digest"] == state.get("goal_comparison_digest")
            and outcome["policy_version"] == state.get("policy_version")
            and all(outcome["evaluation_context"].get(k) == context[k] for k in keys)
        ):
            rows.append(outcome)
    return {
        "status": "observational",
        "outcomes": rows,
        "calibration": calibrate_selection_outcomes(rows),
        "window_limit": limit,
    }


def compare_selection_cohorts(
    repository: Any,
    reference: AgentRun,
    *,
    baseline_run_ids: list[str],
    candidate_run_ids: list[str],
) -> dict[str, Any]:
    """Compare original SQL receipts for frozen paired cases; never grant release."""
    cohorts = []
    scope = _scope(reference)
    for ids in (baseline_run_ids, candidate_run_ids):
        if (
            not 1 <= len(ids) <= 64
            or len(set(ids)) != len(ids)
            or any(not isinstance(item, str) or not item for item in ids)
        ):
            raise SelectionFeedbackBlocked("selection_cohort_invalid")
        cohort = {}
        for identity in ids:
            run = repository.get(identity)
            if run is None or _scope(run) != scope:
                raise SelectionFeedbackBlocked("selection_cohort_scope_changed")
            row = selection_outcome(run)
            context = _context_key(row["evaluation_context"], ("case_id", *_CONTEXT_KEYS))
            if not context or context[0] in cohort:
                raise SelectionFeedbackBlocked("selection_cohort_context_incomplete")
            cohort[context[0]] = (context, row["goal_comparison_digest"], row)
        cohorts.append(cohort)
    baseline, candidate = cohorts
    if baseline.keys() != candidate.keys() or set(baseline_run_ids).intersection(candidate_run_ids):
        raise SelectionFeedbackBlocked("selection_cohort_cases_changed")
    cases = sorted(baseline)
    pairs = []
    for key in cases:
        a, b = baseline[key], candidate[key]
        if a[:2] != b[:2]:
            raise SelectionFeedbackBlocked("selection_cohort_context_changed")
        pairs.append((a[2], b[2]))

    def delta(key):
        return paired_delta([(a[key], b[key]) for a, b in pairs], key != "success")

    labeled, rate = delta("success")
    return {
        "status": "comparable" if labeled == len(pairs) else "incomplete",
        "case_ids": cases,
        "pairs": len(pairs),
        "labeled_pairs": labeled,
        "success_rate_delta": rate,
        "cost_units_delta": delta("cost_units")[1],
        "duration_ms_delta": delta("duration_ms")[1],
        "evidence_digest": canonical_digest(
            [[a["observation_id"], b["observation_id"]] for a, b in pairs]
        ),
        "success_scope": _SUCCESS_SCOPE,
        "causal_improvement_proven": False,
        "production_acceptance": False,
        "release_authorized": False,
    }


def selection_learning_candidate(run: AgentRun) -> dict[str, Any]:
    if not run.metadata.get("plan_selection"):
        return {}
    source = selection_outcome(run)
    if source["success"] is None:
        raise SelectionFeedbackBlocked(source["blocked_reason"])
    return {
        "candidate_id": source["observation_id"],
        "kind": "candidate_plan_selection",
        "source": source,
        "stage": "proposed",
        "acceptance": "BLOCKED",
        "blocked_reason": "independent_holdout_and_release_authority_required",
        "automatically_applied": False,
        "governance": {
            "owner": "existing_evolution_reflection",
            "target": "soft_constraints",
            "stages": ["proposed", "shadow", "canary", "promoted"],
            "training": "existing_OnlineLearner_after_independent_admission",
            "rollback": "restore_previously_authorized_policy_version",
            "required_evidence": [
                "frozen_paired_holdout",
                "independent_judge",
                "release_authority",
                "canary_receipts",
                "rollback_readback",
            ],
        },
    }


def selection_learning_metadata(run: AgentRun) -> dict[str, Any]:
    if not run.metadata.get("plan_selection"):
        return {}
    state, _, _ = _selection(run)
    return {
        "selection_decision_id": state["decision_id"],
        "selection_candidate_id": state["selected_candidate_id"],
        "selection_policy_version": str(state.get("policy_version") or ""),
        "selection_policy_promotion": "independent_evaluation_required",
    }


def stage_selection_learning(run: AgentRun) -> None:
    """Persist intent with the new terminal result, before any bus side effect."""
    if run.status not in {"completed", "failed"} or "selection_learning" in run.metadata:
        return
    try:
        candidate = selection_learning_candidate(run)
    except (SelectionFeedbackBlocked, ValueError, TypeError, KeyError):
        # Invalid observations must not prevent the business result from committing.
        return
    if candidate:
        run.metadata["selection_learning"] = {
            **candidate,
            "queued": False,
            "delivery_status": "pending",
        }


def propose_selection_learning(
    repository: Any, run: AgentRun, *, retry_unconfirmed: bool = False
) -> None:
    """Called after original terminal commit; bus retry never executes a plan."""
    if not run.metadata.get("plan_selection"):
        return
    try:
        committed = repository.get(run.run_id)
        if committed is None or _scope(committed) != _scope(run):
            raise SelectionFeedbackBlocked("selection_source_uncommitted")
        if canonical_digest(committed.metadata.get("plan_selection")) != canonical_digest(
            run.metadata.get("plan_selection")
        ):
            raise SelectionFeedbackBlocked("selection_source_changed")
        candidate = selection_learning_candidate(committed)
    except (SelectionFeedbackBlocked, ValueError, TypeError, KeyError) as exc:
        run.metadata["selection_learning"] = {
            "acceptance": "BLOCKED",
            "blocked_reason": getattr(exc, "code", "selection_evidence_invalid"),
            "automatically_applied": False,
        }
        return
    previous = run.metadata.get("selection_learning") or {}
    if (
        previous.get("candidate_id") == candidate["candidate_id"]
        and previous.get("queued") is True
        and not retry_unconfirmed
    ):
        return
    from app.mod_sdk.neuro_bus_runtime import publish_neuro_event_runtime

    try:
        queued = publish_neuro_event_runtime(
            "evolution.reflect",
            {
                "action": "propose",
                "target": "soft_constraints",
                "deduplication_key": candidate["candidate_id"],
                "critique": "原 SQL 候选选优结果待独立留出、影子和灰度复验；没有发布授权",
                "proposal": candidate,
                "evidence": candidate["source"],
            },
            "ai_service",
        )
    except RECOVERABLE_ERRORS:
        queued = False
    run.metadata["selection_learning"] = {
        **candidate,
        "queued": bool(queued),
        "delivery_status": "queued" if queued else "neurobus_unavailable",
    }


def _authorized_selection(run: AgentRun) -> dict[str, Any]:
    from app.infrastructure.auth.agent_mod_scope import validate_actor_context

    context = run.metadata.get("runtime_context")
    if not isinstance(context, dict):
        raise SelectionFeedbackBlocked("selection_authorization_unavailable")
    try:
        candidate = selection_learning_candidate(run)
    except SelectionFeedbackBlocked:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise SelectionFeedbackBlocked("selection_evidence_invalid") from exc
    if not candidate:
        raise SelectionFeedbackBlocked("selection_evidence_missing")
    if (
        str(context.get("user_id") or "") != str(run.user_id)
        or validate_actor_context(context, raise_on_unavailable=True) is not None
    ):
        raise SelectionFeedbackBlocked("selection_authorization_unavailable")
    return candidate


def receive_selection_learning(payload: dict[str, Any]) -> Any:
    """Recheck the original SQL and live scope before a durable, deduplicated ACK."""
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.domain.neuro.evolution.self_reflection import get_self_reflection_engine

    proposal = payload.get("proposal")
    source = proposal.get("source") if isinstance(proposal, dict) else None
    if not isinstance(source, dict) or not isinstance(source.get("run_id"), str):
        raise SelectionFeedbackBlocked("selection_source_missing")
    run = SQLAlchemyAgentRunRepository().get(source["run_id"])
    if run is None:
        raise SelectionFeedbackBlocked("selection_source_uncommitted")
    candidate = _authorized_selection(run)
    if (
        payload.get("action") != "propose"
        or payload.get("target") != "soft_constraints"
        or payload.get("deduplication_key") != candidate["candidate_id"]
        or proposal != candidate
        or payload.get("evidence") != candidate["source"]
    ):
        raise SelectionFeedbackBlocked("selection_source_changed")
    return get_self_reflection_engine().propose_selection_once(
        candidate_id=candidate["candidate_id"], proposal=candidate, evidence=candidate["source"]
    )


_RETRYABLE_DELIVERIES = ("pending", "queued", "neurobus_unavailable")


def reconcile_selection_learning(
    *, repository: Any, cursor: dict[str, str], stopped, limit=30
) -> int:
    """Retry explicit unconfirmed observations on the existing bounded dispatcher."""
    from sqlalchemy import case, cast, func, or_
    from sqlalchemy.dialects.postgresql import JSONB

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord
    from app.domain.neuro.evolution.self_reflection import get_self_reflection_engine

    if stopped() or not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    page_size = max(1, min(limit, 100))
    with repository.transaction(read_only=True) as db:
        payload = AgentRunRecord.payload_json
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            valid = func.json_valid(payload) == 1
            safe = case((valid, payload), else_="{}")
            delivery = func.json_extract(safe, "$.metadata.selection_learning.delivery_status")
        elif dialect == "postgresql":
            valid = func.pg_input_is_valid(payload, "jsonb")
            safe = cast(case((valid, payload), else_="{}"), JSONB)
            delivery = func.jsonb_extract_path_text(
                safe, "metadata", "selection_learning", "delivery_status"
            )
        else:
            return 0
        rows = (
            db.query(AgentRunRecord.run_id)
            .filter(
                AgentRunRecord.status.in_(("completed", "failed")),
                AgentRunRecord.run_id > cursor.get("after", ""),
                or_(
                    delivery.in_(_RETRYABLE_DELIVERIES),
                    ~valid
                    & payload.contains('"selection_learning"')
                    & payload.contains('"delivery_status"'),
                ),
            )
            .order_by(AgentRunRecord.run_id)
            .limit(page_size)
            .all()
        )
    updated = 0
    for (run_id,) in rows:
        if stopped():
            return updated
        cursor["after"] = run_id
        original = repository.get(run_id)
        if original is None:
            continue
        receipt = original.metadata.get("selection_learning")
        if (
            not isinstance(receipt, dict)
            or receipt.get("delivery_status") not in _RETRYABLE_DELIVERIES
            or type(receipt.get("queued")) is not bool
        ):
            continue
        run = copy.deepcopy(original)
        try:
            candidate = _authorized_selection(original)
            if any(receipt.get(key) != value for key, value in candidate.items()):
                raise SelectionFeedbackBlocked("selection_source_changed")
            patch = get_self_reflection_engine().get_patch(
                "selection-" + candidate["candidate_id"], strict=True
            )
            if patch is not None:
                if (
                    patch.target != "soft_constraints"
                    or patch.proposal != candidate
                    or any(patch.evidence.get(k) != v for k, v in candidate["source"].items())
                ):
                    raise SelectionFeedbackBlocked("selection_receipt_changed")
                run.metadata["selection_learning"] = {
                    **receipt,
                    "queued": True,
                    "delivery_status": "received",
                    "reflection_patch_id": patch.patch_id,
                }
            else:
                propose_selection_learning(repository, run, retry_unconfirmed=True)
        except SelectionFeedbackBlocked as exc:
            run.metadata["selection_learning"] = {
                **receipt,
                "queued": False,
                "delivery_status": "blocked",
                "acceptance": "BLOCKED",
                "blocked_reason": exc.code,
            }
        except RECOVERABLE_ERRORS:
            logger.warning("selection learning receipt remains pending", exc_info=True)
            continue
        if run.metadata.get("selection_learning") != receipt and repository.save_if_unchanged(
            run, original
        ):
            updated += 1
    if len(rows) < page_size:
        cursor.pop("after", None)
    return updated
