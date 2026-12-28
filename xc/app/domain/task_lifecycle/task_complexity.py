"""Source-bound SDK recognition and host strategy advice; never execution authority.

C0–C5 are XCMAX product policy, not an SDK standard. Pydantic validates the
native SDK's report; existing GoalContract and host facts retain all authority.
No model invocation, dispatch, persistence or business callback occurs here.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from xcagi_core import COMPLEXITY_STRATEGIES as STRATEGIES
from xcagi_core import complexity_advice, complexity_budget, dependency_order

from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_source_catalogue,
    validate_goal_contract,
)

TASK_COMPLEXITY_PROTOCOL = "xcmax.task-complexity.v1"
POLICY_VERSION = "001.1"
_LEVELS = tuple(f"C{i}" for i in range(len(STRATEGIES)))
Text = Annotated[str, Field(min_length=1, max_length=1200)]
Identity = Annotated[str, Field(min_length=1, max_length=160)]
Probability = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, le=1_000_000_000)]
Seconds = Annotated[float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class ComplexityDimension(_StrictModel):
    score: Annotated[int, Field(ge=0, le=5)] | None
    confidence: Probability
    evidence: list[Text] = Field(min_length=1, max_length=4)


class ComplexityDimensions(_StrictModel):
    goal: ComplexityDimension
    semantic: ComplexityDimension
    planning: ComplexityDimension
    dependency: ComplexityDimension
    data: ComplexityDimension
    tool: ComplexityDimension
    domain: ComplexityDimension
    collaboration: ComplexityDimension
    time: ComplexityDimension
    resource: ComplexityDimension
    risk: ComplexityDimension
    uncertainty: ComplexityDimension


DIMENSIONS = tuple(ComplexityDimensions.model_fields)


class SourceConstraint(_StrictModel):
    source_id: Identity = Field(description="当前请求用 request，其他来源必须用原目录中的 source_id")
    source_excerpt: Text = Field(description="对应来源中连续的逐字原文")
    text: Text


class ExplicitGoal(SourceConstraint):
    goal_id: Identity


class ImplicitPrerequisite(SourceConstraint):
    goal_id: Identity = Field(description="引用 explicit_goals 的 goal_id 或本前置条件的唯一编号")
    reason: Text


class GoalConflict(_StrictModel):
    goal_ids: list[Identity] = Field(min_length=1, max_length=8)
    reason: Text


class GoalDependency(_StrictModel):
    before: Identity
    after: Identity


class CollaborationEstimate(_StrictModel):
    needed: bool
    benefit: Annotated[float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False)]
    cost: Annotated[float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False)]
    reason: Text


class PersistentGoalAssessment(_StrictModel):
    requested: bool
    evidence: list[Text] = Field(max_length=4)


class ResourceEstimate(_StrictModel):
    """SDK estimates of upcoming work, never billed usage or granted budget."""

    input_tokens: Count | None = Field(default=None, description="预计后续单次请求的最大输入Token")
    output_tokens: Count | None = Field(default=None, description="预计后续单次请求的最大输出Token")
    tool_calls: Count | None = Field(default=None, description="预计原任务剩余工具调用次数")
    compute_seconds: Seconds | None = Field(default=None, description="预计原任务剩余活跃执行秒数")
    cost_units: Count | None = Field(default=None, description="预计原任务剩余费用单位，不是账单")
    confidence: Probability
    evidence: list[Text] = Field(min_length=1, max_length=4)


class ComplexityAssessment(_StrictModel):
    """Semantic claims only; quotes bind claims to the original frozen request."""

    intent: Literal["consultation", "execution", "planning", "persistent_goal"]
    explicit_goals: list[ExplicitGoal] = Field(min_length=1, max_length=64)
    implicit_prerequisites: list[ImplicitPrerequisite] = Field(max_length=32)
    constraints: list[SourceConstraint] = Field(max_length=32)
    conflicts: list[GoalConflict] = Field(max_length=16)
    dimensions: ComplexityDimensions
    required_tools: list[Identity] = Field(max_length=32)
    dependency_edges: list[GoalDependency] = Field(max_length=64)
    collaboration: CollaborationEstimate
    persistent_goal: PersistentGoalAssessment
    confidence: Probability
    resources: ResourceEstimate | None = None

    @model_validator(mode="after")
    def bind_references(self) -> ComplexityAssessment:
        explicit = {goal.goal_id for goal in self.explicit_goals}
        if len(explicit) != len(self.explicit_goals):
            raise ValueError("duplicate goal identity")
        declared = explicit | {item.goal_id for item in self.implicit_prerequisites}
        if any(set(conflict.goal_ids) - declared for conflict in self.conflicts):
            raise ValueError("unknown conflict goal")
        dependencies: dict[str, set[str]] = {identity: set() for identity in declared}
        edges = []
        for edge in self.dependency_edges:
            if edge.before in declared and edge.after in declared and edge.before != edge.after:
                edges.append(edge)
                dependencies[edge.after].add(edge.before)
        if len(edges) != len(self.dependency_edges):
            self.dependency_edges = edges
        if dependency_order(dependencies) is None:
            raise ValueError("conflicting cyclic goal dependencies")
        if len(set(self.required_tools)) != len(self.required_tools):
            raise ValueError("duplicate required capability")
        if self.persistent_goal.requested and not self.persistent_goal.evidence:
            raise ValueError("persistent goal requires original source evidence")
        return self


class HostComplexityFacts(_StrictModel):
    """Only the host constructs this snapshot; it is never part of the MCP input."""

    available_tools: list[Identity] = Field(default_factory=list, max_length=8192)
    catalogue_complete: bool = False
    plan_nodes: Count = 0
    plan_edges: Count = 0
    critical_path: Count = 0
    observed_tool_calls: Count = 0
    completed_tool_calls: Count = 0
    unknown_effects: bool = False
    external_wait: bool = False
    can_delegate: bool = False
    can_plan_graph: bool = False
    can_persist_goal: bool = False
    remaining_tokens: Count | None = None
    remaining_cost_units: Count | None = None
    max_context_tokens: Count | None = None
    max_output_tokens: Count | None = None
    remaining_active_seconds: Seconds | None = None
    model_available: bool = True
    data_bytes: Annotated[int, Field(ge=0, le=1_000_000_000_000_000)] = 0
    data_sources: Count = 0
    data_formats: list[Identity] = Field(default_factory=list, max_length=128)
    data_coverage_complete: bool = True
    tool_risks: dict[Identity, Literal["low", "medium", "high", "critical", "unknown"]] = Field(
        default_factory=dict, max_length=8192
    )
    irrevocable_tools: list[Identity] = Field(default_factory=list, max_length=8192)
    non_idempotent_tools: list[Identity] = Field(default_factory=list, max_length=8192)
    unknown_reversibility_tools: list[Identity] = Field(default_factory=list, max_length=8192)


def _resource_check(
    estimate: ResourceEstimate | None, host: HostComplexityFacts
) -> tuple[dict, list[str]]:
    values = estimate.model_dump(mode="json") if estimate is not None else {}
    inputs, outputs = values.get("input_tokens"), values.get("output_tokens")
    tokens = inputs + outputs if inputs is not None and outputs is not None else None
    checks = [
        ("context_tokens", tokens, host.max_context_tokens),
        ("output_tokens", outputs, host.max_output_tokens),
        ("tokens", tokens, host.remaining_tokens),
        ("cost_units", values.get("cost_units"), host.remaining_cost_units),
        ("active_seconds", values.get("compute_seconds"), host.remaining_active_seconds),
    ]
    reliable = bool(estimate and estimate.confidence >= 0.6 and estimate.tool_calls is not None)
    status, states, reasons = complexity_budget(checks, reliable)
    return {
        "kind": "estimate", "estimate": values or None, "budget_status": status,
        "limits": {key: getattr(host, key) for key in (
            "remaining_tokens", "remaining_cost_units", "max_context_tokens",
            "max_output_tokens", "remaining_active_seconds",
        )},
        "checks": {
            name: {"estimate": amount, "limit": limit, "status": state}
            for (name, amount, limit), state in zip(checks, states, strict=True)
        },
    }, reasons


def validated_complexity_level(assessment: Any) -> int | None:
    """Read an internal host result for existing routers, never grant authority."""
    if not isinstance(assessment, dict):
        return None
    level, confidence = assessment.get("level"), assessment.get("confidence")
    run_id, digest = assessment.get("run_id"), assessment.get("goal_digest")
    if (
        assessment.get("protocol") != TASK_COMPLEXITY_PROTOCOL
        or assessment.get("policy_version") != POLICY_VERSION
        or assessment.get("status") != "assessed"
        or not isinstance(run_id, str)
        or not run_id.strip()
        or len(run_id) > 160
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
        or level not in _LEVELS
        or assessment.get("minimum_level") != level
        or isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.6 <= confidence <= 1
    ):
        return None
    return int(level[1])


def _previous_level(previous: dict[str, Any] | None, contract: dict[str, Any]) -> tuple[int | None, str]:
    if not previous:
        return None, "C2"
    level = previous.get("level") or previous.get("minimum_level")
    if level not in _LEVELS:
        raise ValueError("previous_assessment_level_invalid")
    number = _LEVELS.index(level)
    floor = _LEVELS[max(2, number)]
    if previous.get("source") == "awaiting_sdk_semantics" and previous.get("level") is None:
        # Goal inventory freezes further obligations after this placeholder was
        # created, changing the contract digest. It is not an observed assessment.
        return None, floor
    if (
        previous.get("protocol") != TASK_COMPLEXITY_PROTOCOL
        or previous.get("goal_digest") != contract["digest"]
        or previous.get("run_id") != contract["scope"].get("run_id")
    ):
        raise ValueError("previous_assessment_identity_mismatch")
    # An unknown report's conservative floor is not an observed prior level.
    return (number if previous.get("level") is not None else None), floor


def evaluate_complexity(
    raw: Any,
    contract: dict[str, Any],
    *,
    facts: dict[str, Any] | HostComplexityFacts | None = None,
    previous: dict[str, Any] | None = None,
    answers: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Validate semantic claims and return advice for existing execution components.

    Unknown reports have no asserted C level. Their conservative minimum is C2;
    callers keep the same run/checkpoints and may gather evidence or safely pause.
    A valid report does not prove complete semantic coverage or grant an action.
    """
    goal = validate_goal_contract(contract)
    result: dict[str, Any] = {
        "protocol": TASK_COMPLEXITY_PROTOCOL,
        "policy_version": POLICY_VERSION,
        "run_id": goal["scope"].get("run_id"),
        "goal_digest": goal["digest"],
        "level": None,
        "minimum_level": "C2",
        "strategy": "safe_pause",
        "preferred_strategy": "safe_pause",
        "status": "unknown",
        "confidence": 0.0,
        "confidence_provenance": "model_reported_uncalibrated",
        "reasons": [],
        "risks": {"model_score": None, "model_confidence": 0.0, "host_authorization": "required"},
        "constraints": [],
        "host_constraints": goal["scope"].get("constraints") or {},
        "assessment": None,
        "assessment_digest": None,
        "resources": {
            "kind": "estimate", "estimate": None, "budget_status": "unknown", "limits": {}, "checks": {},
        },
        "evidence_digest": canonical_digest({"goal": goal["digest"], "answers": answers}),
    }
    host = None
    try:
        host = HostComplexityFacts.model_validate(facts or {})
        old_level, result["minimum_level"] = _previous_level(previous, goal)
        result["evidence_digest"] = canonical_digest(
            {"goal": goal["digest"], "answers": answers, "host": host.model_dump(mode="json")}
        )
        if not host.model_available:
            result["resources"], _ = _resource_check(None, host)
            result["reasons"] = ["semantic_model_unavailable"]
            return result
        assessment = ComplexityAssessment.model_validate(raw)
    except (ValidationError, TypeError, ValueError) as exc:
        if host is not None:
            result["resources"], _ = _resource_check(None, host)
        if isinstance(exc, ValidationError):
            details = [
                f"{'.'.join(str(part) for part in item.get('loc', ())[:6]) or 'assessment'}: "
                f"{item.get('msg', '')}"[:200]
                for item in exc.errors()[:8]
            ]
        else:
            details = [str(exc)[:300]] if str(exc) else []
        result["reasons"] = ["invalid_assessment_or_host_facts", *details]
        return result
    report = assessment.model_dump(mode="json")
    result.update(assessment=report, assessment_digest=canonical_digest(report), constraints=report["constraints"])
    result["resources"], resource_errors = _resource_check(assessment.resources, host)
    risk = assessment.dimensions.risk
    result["risks"].update(model_score=risk.score, model_confidence=risk.confidence)
    required = set(assessment.required_tools)
    scores = {"low": 0, "medium": 1, "high": 3, "critical": 5, "unknown": 0}
    risks = [host.tool_risks.get(tool, "unknown") for tool in required]
    result["risks"]["host_risk"] = max(risks, key=tuple(scores).index, default="not_applicable")
    for name in ("irrevocable_tools", "non_idempotent_tools", "unknown_reversibility_tools"):
        result["risks"][name] = sorted(required.intersection(getattr(host, name)))
    result["risks"].update(
        minimum_score=max(
            risk.score or 0, *(scores[value] for value in risks),
            5 if result["risks"]["irrevocable_tools"] else 0,
        ),
        unknown=risk.score is None or "unknown" in risks or bool(result["risks"]["unknown_reversibility_tools"]),
    )
    sources = goal_source_catalogue(goal, answers)
    confidence, level, (strategy, preferred, status), reasons = complexity_advice(
        assessment,
        host,
        {k: (v.score, v.confidence) for k, v in assessment.dimensions if k != "risk"},
        {key: value["text"] for key, value in sources.items()},
        (
            goal["scope"].get("requested_deliverable") == "action_plan",
            len(assessment.dependency_edges), bool(assessment.conflicts), old_level,
        ),
        resource_errors,
    )
    if level is not None:
        result["level"] = result["minimum_level"] = _LEVELS[level]
    result.update(
        confidence=confidence, strategy=strategy, preferred_strategy=preferred,
        status=status, reasons=reasons,
    )
    return result
