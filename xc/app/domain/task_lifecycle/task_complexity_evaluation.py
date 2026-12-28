"""Frozen classification comparisons over independently labelled receipt projections.

The caller supplies an independently retained dataset digest and SQL-readback
results. This is a product acceptance rule, not a model, trainer, evidence store
or assertion that a supplied receipt digest has been externally attested.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from xcagi_core import compare_complexity

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

PROTOCOL: Literal["xcmax.complexity-evaluation.v1"] = "xcmax.complexity-evaluation.v1"
Level = Literal["C0", "C1", "C2", "C3", "C4", "C5"]
Strategy = Literal[
    "direct_answer", "single_tool", "single_agent", "plan_graph", "multi_agent", "persistent_goal"
]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Identity = Annotated[str, Field(min_length=1, max_length=160)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ComplexityCase(_Strict):
    sample_id: Identity
    independent_case_id: Identity
    input_digest: Digest
    expected_level: Level
    expected_strategy: Strategy
    major_risk: bool
    label_evidence_digest: Digest


class ComplexityDataset(_Strict):
    protocol: Literal["xcmax.complexity-evaluation.v1"] = PROTOCOL
    dataset_id: Identity
    labeler_id: Identity
    labeler_source_sha: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    evidence_scope: Literal["independent_live", "fixture_only"]
    cases: Annotated[list[ComplexityCase], Field(min_length=1, max_length=10000)]


class ComplexityTrial(_Strict):
    sample_id: Identity
    input_digest: Digest
    run_id: Identity
    source_sha: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    policy_version: Identity
    environment_digest: Digest
    assessment_id: Identity
    assessment_digest: Digest
    level: Level | None
    strategy: Strategy | Literal["safe_pause"]
    status: Literal["assessed", "degraded", "blocked", "unknown", "skipped"]
    risk_detected: bool | None
    model_receipt_digest: Digest | None
    business_result_digest: Digest | None
    verification_status: Literal["verified", "failed", "unavailable"]
    task_lost: bool | None
    duplicate_effect: bool | None


def _indexed(rows, key: str) -> dict[str, Any]:
    index = {getattr(row, key): row for row in rows}
    if len(index) != len(rows):
        raise ValueError(f"duplicate_{key}")
    return index


def evaluate_complexity_regression(
    dataset: dict[str, Any],
    baseline: list[dict[str, Any]],
    candidate: list[dict[str, Any]],
    *,
    expected_dataset_digest: str,
) -> dict[str, Any]:
    """Compare the exact frozen cases; a missing/unknown row never improves a rate.

    PASS is a gate recommendation for this supplied evidence set, not publication
    authority. No policy or OnlineLearner weights are mutated here. Fixture tests
    can exercise all rules but can never satisfy independent live acceptance.
    """
    report: dict[str, Any] = {
        "protocol": PROTOCOL,
        "status": "BLOCKED",
        "reasons": [],
        "dataset_digest": None,
        "baseline": None,
        "candidate": None,
        "regressed_samples": [],
        "promote_policy": False,
    }
    try:
        frozen = ComplexityDataset.model_validate(dataset)
        digest = canonical_digest(frozen.model_dump(mode="json"))
        report["dataset_digest"] = digest
        if not expected_dataset_digest or digest != expected_dataset_digest:
            raise ValueError("frozen_dataset_mismatch")
        cases = _indexed(frozen.cases, "sample_id")
        for key in ("independent_case_id", "input_digest", "label_evidence_digest"):
            _indexed(frozen.cases, key)
        old = _indexed([ComplexityTrial.model_validate(row) for row in baseline], "sample_id")
        new = _indexed([ComplexityTrial.model_validate(row) for row in candidate], "sample_id")
        if set(cases) != set(old) or set(cases) != set(new):
            raise ValueError("frozen_case_inventory_mismatch")
        for rows in (old, new):
            _indexed(list(rows.values()), "run_id")
            _indexed(list(rows.values()), "assessment_id")
            identities = {(r.source_sha, r.policy_version, r.environment_digest) for r in rows.values()}
            if len(identities) != 1:
                raise ValueError("mixed_candidate_identity")
            if any(row.source_sha == frozen.labeler_source_sha for row in rows.values()):
                raise ValueError("independent_labeler_identity_required")
            if any(row.input_digest != cases[key].input_digest for key, row in rows.items()):
                raise ValueError("frozen_input_mismatch")
        if (
            next(iter(old.values())).environment_digest
            != next(iter(new.values())).environment_digest
        ):
            raise ValueError("environment_mismatch")
    except (ValidationError, ValueError, TypeError, KeyError, RecursionError) as exc:
        # Validation error strings may include private inputs; record only codes.
        reason = (
            str(exc)
            if type(exc) is ValueError and str(exc).replace("_", "").isalnum()
            else "invalid_evaluation_contract"
        )
        report.update(status="INCOMPARABLE", reasons=[reason])
        return report

    # The core only compares independently bound evidence. Even PASS cannot publish.
    report.update(compare_complexity(cases, old, new, frozen.evidence_scope == "independent_live"))
    return report
