"""Frozen host candidates only. Neither score nor OR-Tools schedule grants authority."""

from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from itertools import accumulate
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from xcagi_core import rank_plans, score_plan, stress_plan, uncovered_goals

from app.utils.path_io.json_records import canonical_digest as selection_digest

Metric = Literal[
    "quality", "success", "risk", "cost", "time", "recovery", "resource", "reuse", "adaptability"
]
WEIGHTS: dict[Metric, float] = {
    "quality": 0.25,
    "success": 0.20,
    "risk": 0.15,
    "cost": 0.10,
    "time": 0.10,
    "recovery": 0.05,
    "resource": 0.05,
    "reuse": 0.05,
    "adaptability": 0.05,
}
_METRIC_ORDER = {key: i for i, key in enumerate(WEIGHTS)}
_HASH = r"^[a-f0-9]{64}$"
_MAX_INT = 2_000_000_000


class _Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True
    )


class ModelEstimate(_Contract):
    """Generator predictions stay explicitly untrusted, including confidence."""

    value: float | None = Field(default=None, ge=0, le=1)
    confidence: float = Field(default=0.0, ge=0, le=1)
    rationale: str = Field(default="", max_length=2000)


class CandidatePlan(_Contract):
    candidate_id: str = Field(min_length=1, max_length=80)
    strategy: Literal[
        "direct", "serial", "parallel", "delegation", "hybrid", "recovery", "wait", "compensation"
    ]
    revision: dict[str, Any]
    schema_digests: dict[str, str] = Field(max_length=128)
    predictions: dict[Metric, ModelEstimate] = Field(default_factory=dict, max_length=9)
    provenance: dict[str, str] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def bounded(self) -> CandidatePlan:
        try:
            encoded = json.dumps(self.revision, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("candidate revision must be canonical JSON") from exc
        if len(encoded) > 131072:
            raise ValueError("candidate revision is too large")
        if any(not re.fullmatch(_HASH, value) for value in self.schema_digests.values()):
            raise ValueError("schema digests must be SHA256")
        if any(len(key) > 80 or len(value) > 2000 for key, value in self.provenance.items()):
            raise ValueError("candidate provenance is too large")
        return self


class CandidateSet(_Contract):
    protocol: Literal["candidate_plans.v1"] = "candidate_plans.v1"
    context_digest: str = Field(pattern=_HASH)
    candidates: list[CandidatePlan] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def identities(self) -> CandidateSet:
        if len({item.candidate_id for item in self.candidates}) != len(self.candidates):
            raise ValueError("candidate identities must be unique")
        return self


class Signal(_Contract):
    """One is best. Unknowns retain the full interval. Only the host classifies evidence."""

    value: float | None = Field(default=None, ge=0, le=1)
    source: Literal[
        "measured", "independent_review", "catalog", "simulation", "model_estimate", "unknown"
    ] = "unknown"
    confidence: float = Field(default=0.0, ge=0, le=1)
    evidence_digest: str = ""

    @model_validator(mode="after")
    def provenance(self) -> Signal:
        if self.value is None or self.source == "unknown":
            if self.value is not None or self.confidence != 0 or self.source != "unknown":
                raise ValueError("unknown signals have no value or confidence")
        elif not re.fullmatch(_HASH, self.evidence_digest):
            raise ValueError("known signals require bound evidence")
        return self


class ScheduleNode(_Contract):
    node_id: str = Field(min_length=1, max_length=200)
    duration_ms: int = Field(ge=0, le=_MAX_INT)
    depends_on: list[str] = Field(default_factory=list, max_length=128)
    resources: dict[str, int] = Field(default_factory=dict, max_length=32)
    release_ms: int = Field(default=0, ge=0, le=_MAX_INT)

    @model_validator(mode="after")
    def demands(self) -> ScheduleNode:
        if any(type(v) is not int or not 0 < v <= 1024 for v in self.resources.values()):
            raise ValueError("resource demands must be bounded positive integers")
        if len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError("dependency identities must be unique")
        return self


class CandidateEvaluation(_Contract):
    """Only the host adapter constructs this type, after original policy checks."""

    candidate_id: str = Field(min_length=1, max_length=80)
    fingerprint: str = Field(pattern=_HASH)
    constraint_status: Literal["FEASIBLE", "INFEASIBLE", "UNKNOWN"]
    rejection_reasons: list[str] = Field(default_factory=list, max_length=64)
    signals: dict[Metric, Signal] = Field(default_factory=dict, max_length=9)
    cost_units: int = Field(ge=0, le=_MAX_INT)
    duration_ms: int = Field(ge=0, le=_MAX_INT)
    schedule_nodes: list[ScheduleNode] = Field(default_factory=list, max_length=128)
    resource_capacities: dict[str, int] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def capacities(self) -> CandidateEvaluation:
        if any(type(v) is not int or not 0 < v <= 1024 for v in self.resource_capacities.values()):
            raise ValueError("resource capacities must be bounded positive integers")
        if self.constraint_status == "FEASIBLE" and self.rejection_reasons:
            raise ValueError("rejected candidate cannot be feasible")
        return self


class SelectionPolicy(_Contract):
    """Frozen host policy. Never populate this object from the MCP arguments."""

    weights: dict[Metric, float] = Field(default_factory=lambda: dict(WEIGHTS))
    minimum_confidence: float = Field(default=0.5, ge=0, le=1)
    budget_units: int = Field(default=_MAX_INT, ge=0, le=_MAX_INT)
    deadline_ms: int = Field(default=_MAX_INT, ge=0, le=_MAX_INT)
    solver: Literal["auto", "enumeration", "cp_sat"] = "auto"
    solver_timeout_seconds: float = Field(default=1.0, gt=0, le=5)
    current_candidate_id: str | None = Field(default=None, min_length=1, max_length=80)
    switch_cost: float = Field(default=0.0, ge=0, le=1)
    switch_margin: float = Field(default=0.0, ge=0, le=1)

    @model_validator(mode="after")
    def normalized(self) -> SelectionPolicy:
        if set(self.weights) != set(WEIGHTS) or any(
            value < 0 or not math.isfinite(value) for value in self.weights.values()
        ):
            raise ValueError("policy must define all nine nonnegative weights")
        if not math.isclose(sum(self.weights.values()), 1.0, abs_tol=1e-9):
            raise ValueError("policy weights must sum to one")
        return self


def _score(row: CandidateEvaluation, policy: SelectionPolicy):
    signals = row.signals
    metrics = []
    for k in WEIGHTS:
        s = signals.get(k)
        metrics.append((policy.weights[k], s.value if s else None, s.confidence if s else 0.0))
    return score_plan(metrics, [_METRIC_ORDER[key] for key in signals])


def _projection(row, score):
    lower, upper, point, confidence, vector = score
    signals = row.signals
    return {
        "uncertainty_method": "policy_band_not_statistical_confidence_interval",
        "lower": lower,
        "upper": upper,
        "point": point,
        "confidence": confidence,
        "unknown_dimensions": sorted(
            k for k in WEIGHTS if k not in signals or signals[k].value is None
        ),
        "lower_dimensions": dict(zip(WEIGHTS, vector, strict=True)),
        "evidence_sources": {k: signals[k].source if k in signals else "unknown" for k in WEIGHTS},
    }


def score_candidate(row: CandidateEvaluation, policy: SelectionPolicy) -> dict[str, Any]:
    return _projection(row, _score(row, policy))


def _schedule_valid(
    row: CandidateEvaluation, schedule: dict[str, list[int]], deadline: int
) -> bool:
    nodes = {node.node_id: node for node in row.schedule_nodes}
    if schedule.keys() != nodes.keys():
        return False
    changes = {name: Counter() for name in row.resource_capacities}
    for key, node in nodes.items():
        start, end = schedule[key]
        if start < node.release_ms or end - start != node.duration_ms or end > deadline:
            return False
        if any(start < schedule[parent][1] for parent in node.depends_on):
            return False
        for resource, amount in node.resources.items():
            if resource not in changes:
                return False
            changes[resource][start] += amount
            changes[resource][end] -= amount
    for name, events in changes.items():
        peak = max(accumulate(events[t] for t in sorted(events)), default=0)
        if peak > row.resource_capacities[name]:
            return False
    return True


def _solve_schedule(
    rows: list[CandidateEvaluation], scores: dict[str, dict], policy: SelectionPolicy
) -> tuple[str, str | None, dict[str, list[int]], str, dict[str, Any]]:
    import importlib

    try:
        ortools = importlib.import_module("ortools")
        cp_model = importlib.import_module("ortools.sat.python.cp_model")
    except ImportError:
        return "UNKNOWN", None, {}, "ortools_unavailable", {}
    model, solver = cp_model.CpModel(), cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = policy.solver_timeout_seconds
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    chosen = {}
    variables: dict[str, dict[str, tuple[Any, Any]]] = {}
    objective = {}
    for index, row in enumerate(rows):
        key = row.candidate_id
        chosen[key] = selected = model.new_bool_var(f"candidate_{index}")
        intervals = {}
        variables[key] = times = {}
        for node in row.schedule_nodes:
            start = model.new_int_var(0, policy.deadline_ms, f"s_{index}_{node.node_id}")
            end = model.new_int_var(0, policy.deadline_ms, f"e_{index}_{node.node_id}")
            intervals[node.node_id] = model.new_optional_interval_var(
                start, node.duration_ms, end, selected, f"i_{index}_{node.node_id}"
            )
            model.add(start >= node.release_ms).only_enforce_if(selected)
            times[node.node_id] = (start, end)
        for node in row.schedule_nodes:
            for parent in node.depends_on:
                start, end = times[node.node_id][0], times[parent][1]
                model.add(start >= end).only_enforce_if(selected)
        for resource, capacity in row.resource_capacities.items():
            users = [node for node in row.schedule_nodes if resource in node.resources]
            if users:
                model.add_cumulative(
                    [intervals[node.node_id] for node in users],
                    [node.resources[resource] for node in users],
                    capacity,
                )
        value = round(scores[key]["lower"] * 1_000_000)
        objective[key] = value * (len(rows) + 1) - index
    model.add_exactly_one(list(chosen.values()))
    model.maximize(sum(var * objective[k] for k, var in chosen.items()))
    result = solver.solve(model)
    status = solver.status_name(result)
    proof = {
        "version": ortools.__version__,
        "status": status,
        "objective_value": solver.objective_value,
        "best_objective_bound": solver.best_objective_bound,
        "objective_precision": 1e-6,
    }
    if status not in {"OPTIMAL", "FEASIBLE"}:
        return status, None, {}, "constraint_solver", proof
    winners = [key for key, variable in chosen.items() if solver.value(variable)]
    if len(winners) != 1:
        return "MODEL_INVALID", None, {}, "solver_selection_mismatch", proof
    identity = winners[0]
    row = next(item for item in rows if item.candidate_id == identity)
    times = variables[identity]
    schedule = {k: [solver.value(a), solver.value(b)] for k, (a, b) in times.items()}
    if not _schedule_valid(row, schedule, policy.deadline_ms):
        return "MODEL_INVALID", None, {}, "solver_schedule_mismatch", proof
    if not math.isclose(solver.objective_value, objective[identity], abs_tol=0.01):
        return "MODEL_INVALID", None, {}, "solver_objective_mismatch", proof
    return status, identity, schedule, "constraint_solver", proof


def select_candidates(
    candidate_set: CandidateSet,
    evaluations: list[CandidateEvaluation],
    policy: SelectionPolicy | None = None,
) -> dict[str, Any]:
    """Recompute all scores; return a proposal, never an execution permit."""
    policy = policy or SelectionPolicy()
    frozen = candidate_set.model_dump(mode="json")
    source = {
        "candidates": frozen,
        "evaluations": [row.model_dump(mode="json") for row in evaluations],
        "policy": policy.model_dump(mode="json"),
    }
    report: dict[str, Any] = {
        "protocol": "plan_selection.v1",
        "context_digest": candidate_set.context_digest,
        "candidate_set_digest": selection_digest(frozen),
        "input_digest": selection_digest(source),
        "selected_candidate_id": None,
        "status": "UNKNOWN",
        "solver": "enumeration",
        "optimality_scope": "frozen_candidate_set_and_explicit_lower_bound_objective",
        "execution_authorized": False,
        "verified": False,
        "scores": {},
        "rejected": {},
        "pareto_candidate_ids": [],
        "schedule": {},
        "reason": "",
    }
    ids = {row.candidate_id for row in candidate_set.candidates}
    rows = {row.candidate_id: row for row in evaluations}
    current = policy.current_candidate_id
    if (
        len(evaluations) != len(ids)
        or rows.keys() != ids
        or (current is not None and current not in ids)
    ):
        return {**report, "status": "MODEL_INVALID", "reason": "evaluation_identity_mismatch"}
    raw = {k: _score(row, policy) for k, row in rows.items()}
    scores = report["scores"] = {k: _projection(rows[k], v) for k, v in raw.items()}
    valid, report["rejected"], unknown, report["pareto_candidate_ids"], best, blocked = rank_plans(
        [(rows[k], raw[k]) for k in sorted(rows)],
        (policy.budget_units, policy.deadline_ms, policy.minimum_confidence),
        (current, policy.switch_cost, policy.switch_margin),
    )
    if not valid:
        status = "UNKNOWN" if unknown else "INFEASIBLE"
        return {**report, "status": status, "reason": "no_eligible_candidate"}
    eligible = [rows[k] for k in valid]
    # Pareto-dominated candidates can still be the only schedulable plans.
    complex_constraints = any(row.schedule_nodes for row in eligible)
    if policy.solver == "enumeration" and complex_constraints:
        return {**report, "reason": "constraint_solver_required"}
    if policy.solver == "cp_sat" or complex_constraints:
        report["solver"] = "ortools_cp_sat"
        report["objective_precision"] = 1e-6
        status, selected, schedule, reason, proof = _solve_schedule(eligible, scores, policy)
        report["solver_proof"] = proof
        report["schedule"] = schedule
    else:
        status, selected, reason = "OPTIMAL", best, "finite_candidate_enumeration"
    if selected in blocked:
        status, selected, reason = "UNKNOWN", None, "switch_gain_not_established"
        report.update(schedule={}, continue_candidate_id=current)
    report.update(status=status, selected_candidate_id=selected, reason=reason)
    return report


def simulate_scenarios(
    candidate_set: CandidateSet,
    evaluations: list[CandidateEvaluation],
    policy: SelectionPolicy,
    scenarios: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Host-authored fault simulations provide no evidence of real-world success."""
    if len(scenarios) > 16:
        raise ValueError("at most sixteen scenarios")
    output = []
    allowed = {"name", "failed_candidates", "unavailable_resources", "weights"}
    allowed.update({"duration_multiplier", "cost_multiplier"})
    for scenario in scenarios:
        if set(scenario) - allowed or not isinstance(scenario.get("name"), str):
            raise ValueError("invalid scenario")
        duration = scenario.get("duration_multiplier", 1.0)
        cost = scenario.get("cost_multiplier", 1.0)
        for v in (duration, cost):
            if type(v) not in {float, int} or not math.isfinite(v) or not 0 <= v <= 100:
                raise ValueError("invalid scenario multiplier")
        for key in ("failed_candidates", "unavailable_resources"):
            values = scenario.get(key, [])
            if not isinstance(values, list) or len(values) > 128:
                raise ValueError("invalid scenario identity list")
            if any(not isinstance(v, str) or len(v) > 80 for v in values):
                raise ValueError("invalid scenario identity list")
        copies = []
        failed = scenario.get("failed_candidates", [])
        unavailable = set(scenario.get("unavailable_resources", []))
        for original in evaluations:
            data = original.model_dump(mode="json")
            nodes, signals = data["schedule_nodes"], data["signals"]
            benefits = [signals.get(k, {}).get("value") for k in ("cost", "time")]
            durations = [n["duration_ms"] for n in nodes]
            observed = (original.cost_units, original.duration_ms, durations, benefits)
            units, ms, times, updates = stress_plan((cost, duration), observed)
            data.update(cost_units=units, duration_ms=ms)
            for node, elapsed in zip(nodes, times, strict=True):
                node["duration_ms"] = elapsed
            for metric, value in zip(("cost", "time"), updates, strict=True):
                if value is not None:
                    signals[metric].update(
                        value=value,
                        source="simulation",
                        evidence_digest=selection_digest([scenario, original.fingerprint, metric]),
                    )
            if original.candidate_id in failed or any(
                unavailable & n["resources"].keys() for n in nodes
            ):
                data["constraint_status"] = "INFEASIBLE"
                data["rejection_reasons"] = [*data["rejection_reasons"], "scenario_fault"]
            copies.append(CandidateEvaluation.model_validate(data))
        changed_policy = policy.model_dump(mode="json")
        if "weights" in scenario:
            changed_policy["weights"] = copy.deepcopy(scenario["weights"])
        changed = SelectionPolicy.model_validate(changed_policy)
        result = select_candidates(candidate_set, copies, changed)
        output.append(
            {
                "name": scenario["name"],
                "source": "simulation",
                "observed_business_outcome": False,
                "scenario_digest": selection_digest(scenario),
                "result": result,
            }
        )
    return output


class _SelectionObligation(_Contract):
    model_config = ConfigDict(str_strip_whitespace=False)
    obligation_id: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=256)
    source: str = Field(min_length=1, max_length=4000)
    kind: Literal["reply", "read", "write", "constraint", "planned_action", "verification"]
    applicability: Literal["remaining_child", "outside_child", "unknown"]
    reason: str = Field(min_length=1, max_length=1000)


class _SelectionSource(_Contract):
    source_id: str = Field(min_length=1, max_length=256)
    status: Literal["enumerated", "context_only", "unknown"]
    reason: str = Field(min_length=1, max_length=1000)


class _SelectionInventory(_Contract):
    obligations: list[_SelectionObligation] = Field(min_length=1, max_length=64)
    source_coverage: list[_SelectionSource] = Field(min_length=1, max_length=256)
    unknowns: list[str] = Field(max_length=64)


class _SelectionReceipt(_Contract):
    parent_goal_digest: str = Field(pattern=_HASH)
    child_run_id: str = Field(min_length=1, max_length=200)
    decision_id: str = Field(pattern=_HASH)
    plan_version: int = Field(ge=0, le=64)
    inventory_digest: str = Field(pattern=_HASH)
    inventory: _SelectionInventory
    digest: str = Field(pattern=_HASH)


def frozen_selection_obligations(
    contract: dict[str, Any], rows: list[dict[str, Any]], *, answers: Any = ()
) -> list[dict[str, Any]]:
    """Reject invalid selected receipts. Ordinary runs have no frozen obligations."""
    from app.domain.task_lifecycle.agent_runtime_contract import validate_goal_contract
    from app.domain.task_lifecycle.goal_review_models import goal_source_catalogue

    obligations: dict[tuple[str, str, str], dict[str, Any]] = {}
    child_proofs: dict[str, str] = {}
    for row in rows:
        receipt = row.get("receipt") if isinstance(row, dict) else None
        if not isinstance(receipt, dict) or "candidate_selection" not in receipt:
            continue
        raw = receipt["candidate_selection"]
        try:
            proof = _SelectionReceipt.model_validate(raw)
            if proof.model_dump(mode="json") != raw:
                raise ValueError("selection receipt cannot normalize bound source values")
            validate_goal_contract(contract)
        except (ValueError, TypeError) as exc:
            raise ValueError("selection_receipt_contract_invalid") from exc
        bound = {k: v for k, v in raw.items() if k != "digest"}
        if proof.digest != selection_digest(bound):
            raise ValueError("selection_receipt_digest_mismatch")
        if proof.parent_goal_digest != contract["digest"]:
            raise ValueError("selection_parent_goal_mismatch")
        identities = [row[key] for key in ("child_run_id", "evidence_id") if key in row]
        ids = [receipt.get("run_id"), *identities]
        child = proof.child_run_id
        if not identities or any(value != child for value in ids):
            raise ValueError("selection_child_identity_mismatch")
        revision = receipt.get("plan_revision") or {}
        version = revision.get("version", 0) if isinstance(revision, dict) else None
        if type(version) is not int or version != proof.plan_version:
            raise ValueError("selection_plan_version_mismatch")
        if child_proofs.setdefault(child, proof.digest) != proof.digest:
            raise ValueError("selection_receipt_conflict")
        if proof.inventory_digest != selection_digest(raw["inventory"]):
            raise ValueError("selection_inventory_digest_mismatch")
        inventory = proof.inventory
        items, entries = inventory.obligations, inventory.source_coverage
        coverage = {e.source_id: e.status for e in entries}
        uncertain = any(o.applicability == "unknown" for o in items)
        if inventory.unknowns or uncertain or any(e.status == "unknown" for e in entries):
            raise ValueError("selection_inventory_unknown")
        sources = goal_source_catalogue(contract, answers)
        if len(coverage) != len(entries) or len({o.obligation_id for o in items}) != len(items):
            raise ValueError("selection_inventory_duplicate")
        if set(goal_source_catalogue(contract)) - set(coverage):
            raise ValueError("selection_inventory_source_missing")
        if coverage["request"] != "enumerated":
            raise ValueError("selection_inventory_request_omitted")
        if coverage.get("host:constraints", "enumerated") != "enumerated":
            raise ValueError("selection_inventory_host_constraints_omitted")
        mentioned = {o.source_id for o in items}
        for source_id, status in coverage.items():
            if (status == "enumerated") != (source_id in mentioned):
                raise ValueError("selection_inventory_source_mismatch")
            if not source_id.startswith("child:") and source_id not in sources:
                raise ValueError("selection_inventory_source_unknown")
        local_obligations = set()
        for item in items:
            if item.source_id not in coverage or not item.source.strip():
                raise ValueError("selection_inventory_source_mismatch")
            if item.source_id.startswith("child:"):
                continue  # Internal implementation contracts do not enlarge the parent goal.
            src = sources.get(item.source_id)
            if not src or item.source not in src["text"] or item.kind not in src["allowed_kinds"]:
                raise ValueError("selection_obligation_source_mismatch")
            key = (item.source_id, item.kind, item.source)
            if key in local_obligations:
                raise ValueError("selection_inventory_ambiguous_obligations")
            local_obligations.add(key)
            data = item.model_dump(mode="json")
            data.update(selection_child_run_id=child, selection_decision_id=proof.decision_id)
            obligations.setdefault(key, data)
    return list(obligations.values())


def selection_goal_coverage_errors(
    contract: dict[str, Any], rows: list[dict[str, Any]], review: Any, *, answers: Any = ()
) -> list[str]:
    """Even outside-child obligations need distinct satisfied goals at final verification."""
    from app.domain.task_lifecycle.goal_review_models import GoalReview, goal_source_catalogue

    try:
        obligations = frozen_selection_obligations(contract, rows, answers=answers)
    except (ValueError, TypeError, KeyError) as exc:
        return [str(exc) if str(exc).startswith("selection_") else "selection_inventory_invalid"]
    if not obligations:
        return []
    try:
        reviewed = GoalReview.model_validate(review)
    except (ValueError, TypeError):
        return ["selection_final_review_invalid"]
    if len({item.goal_id for item in reviewed.goals}) != len(reviewed.goals):
        return ["selection_final_goal_duplicate"]
    sources = goal_source_catalogue(contract, answers)
    goals = [
        (g.source_id, g.kind, g.source)
        for g in reviewed.goals
        if g.status == "satisfied"
        and g.source_id in sources
        and g.source in sources[g.source_id]["text"]
    ]
    items = [(o["source_id"], o["kind"], o["source"]) for o in obligations]
    return [
        f"selection_obligation_unverified:{item['selection_child_run_id']}:{item['obligation_id']}"
        for item in (obligations[i] for i in uncovered_goals(items, goals))
    ]
