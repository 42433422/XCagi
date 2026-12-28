"""Read observed goal outcomes from the original SQL runs; never grant model access.

These are task-outcome associations, not causal model-quality measurements. The
caller supplies trusted account/tenant/Mod scope and authorized routes.
No model request, new ledger, or background work is created by this query.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from typing import Any, TypedDict

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from xcagi_core import feedback_evidence, feedback_rates

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.application.agent_runtime.goal_admission import (
    INVENTORY_KEY,
    attribute_segment_review,
    merge_review_segments,
    require_goal_inventory,
    review_segment_plan,
    validate_review_segment,
    validate_saved_review_segments,
)
from app.application.agent_runtime.goal_verification_task import (
    _identity,
    file_citation_catalogue,
    resolve_file_citations,
    verbatim_blocks,
)
from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
from app.db.models.agent import AgentRunRecord
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    goal_report_coverage,
    runtime_file_evidence,
    valid_compensation_review,
)
from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
from app.domain.task_lifecycle.goal_review_models import (
    GoalReview,
    decode_review_json,
    language_continuity_feedback,
    normalize_review_provenance,
    readonly_goal_response_text,
)

logger = logging.getLogger(__name__)
_MAX_RECORD_BYTES = 1_048_576
_MAX_HISTORY_BYTES = 8_388_608


class ModelQualityObservation(TypedDict):
    samples: int
    pass_rate: float | None
    observed: bool


def _recorded_review(
    metadata: dict[str, Any],
    job: dict[str, Any],
    report: dict[str, Any],
    contract: dict[str, Any],
    snapshot: dict[str, Any],
    output: str,
    raw: dict[str, Any],
) -> bool:
    """Rebuild judgments from uniquely settled Responses, including every segment."""
    file_evidence = runtime_file_evidence(contract, snapshot)
    sources = file_citation_catalogue(file_evidence or {})[1]
    response_blocks = {
        f"r{index}": block for index, block in enumerate(verbatim_blocks(output), start=1)
    }

    def decode(response):
        if response.get("status") != "completed":
            raise ValueError("Original verifier response is not a completed read-only report")
        review = decode_review_json(readonly_goal_response_text(response))
        review = normalize_review_provenance(review, contract)
        if file_evidence is not None:
            resolve_file_citations(review, sources, response_blocks)
        return GoalReview.model_validate(review).model_dump()

    segments = report.get("segments")
    if segments is None:
        if job.get("review_segments") is not None:
            return False
        review = decode(raw)
    else:
        saved = job.get("review_segments")
        if not isinstance(segments, dict) or not isinstance(saved, dict):
            return False
        validate_saved_review_segments(job, metadata, saved)
        count = len(saved["responses"])
        if (
            count < 2
            or segments.get("completed") != count
            or segments.get("total") != count
            or segments.get("plan_digest") != saved.get("plan_digest")
            or saved["responses"][-1]["response"] != raw
        ):
            return False
        # One-item groups reveal the exact item count, including continuation
        # text. Only widths that could produce the saved count need rechecking.
        plan = review_segment_plan(contract, 896)
        if not plan:
            return False
        size = len(plan["items"])
        for width in range(1, 17):
            if (size + width - 1) // width == count:
                if width > 1:
                    plan = review_segment_plan(contract, 512 + 384 * width)
                if plan and plan["digest"] == saved["plan_digest"]:
                    break
        else:
            return False
        completed = {
            (a["segment"], a["response_id"]) for a in report["attempts"]
            if a.get("response_status") == "completed"
            and isinstance(a.get("segment"), (int, float))
            and isinstance(a.get("response_id"), str)
        }
        parts = []
        for index, row in enumerate(saved["responses"]):
            if (index + 1, row["response"]["id"]) not in completed:
                return False
            part = decode(row["response"])
            validate_review_segment(part, plan, index, contract["request"]["text"])
            parts.append(part)
        review = attribute_segment_review(
            merge_review_segments(parts), contract, snapshot["answers"]
        )
    if continuity := language_continuity_feedback(contract["request"], output):
        review["feedback"] = ""
        review["violations"] = [
            v for v in review["violations"] if "沿用" not in v and "语言" not in v
        ]
        review["violations"].append(continuity)
    return bool(review == GoalReview.model_validate(report.get("review")).model_dump())


def _run_outcome(run: AgentRun) -> tuple[str, bool] | None:
    metadata = run.metadata.get("xiaox_runtime")
    job = run.metadata.get(JOB_KEY)
    report = run.metadata.get("runtime_goal_verification")
    if not isinstance(metadata, dict) or not isinstance(job, dict) or not isinstance(report, dict):
        return None
    calls = metadata.get("calls", {})
    if not isinstance(calls, dict) or len(calls) > 1024 or not all(isinstance(c, dict) for c in calls.values()):
        return None
    evidence = feedback_evidence(
        metadata, job, report, run.status, run.metadata.get(INVENTORY_KEY), VERIFIER_VERSION, canonical_digest
    )
    if evidence is None:
        return None
    route, positive, has_inventory, raw = evidence
    contract = run.metadata["runtime_goal_contract"]
    if has_inventory or contract.get("obligations"):
        require_goal_inventory(run)
    config = metadata.get("runtime_config") or {}
    authorized = config.get("authorized_model_routes", [config.get("route_identity")])
    if (
        not isinstance(authorized, list)
        or not all(isinstance(item, str) for item in authorized)
        or route not in authorized
    ):
        return None
    rows = [{"call_id": key, **row} for key, row in calls.items()]
    if not all(map(receipt_verified, rows)):
        return None
    output = job.get("output")
    if (
        not isinstance(output, str)
        or not output.strip()
        or report.get("report_digest")
        != canonical_digest({key: value for key, value in report.items() if key != "report_digest"})
    ):
        return None
    identity = _identity(run, rows, output)
    if any(job.get(key) != value for key, value in identity.items()) or any(
        report.get(key) != identity[key]
        for key in ("goal_digest", "evidence_digest", "response_digest")
    ):
        return None
    answers = goal_answers(run)
    snapshot = goal_evidence_snapshot(contract, rows, output, answers)
    if not _recorded_review(metadata, job, report, contract, snapshot, output, raw):
        return None
    coverage = goal_report_coverage(contract, rows, output, answers, report)
    if positive:
        return (route, True) if coverage["completed"] else None
    review = report.get("review")
    if (
        isinstance(review, dict)
        and valid_compensation_review(review, contract, snapshot, output)
        and (
            any(goal["status"] == "unmet" for goal in review["goals"])
            or review["violations"]
            or review["uncovered_sources"]
        )
    ):
        return route, False
    return None


def model_quality_feedback(
    repository: AgentRunRepository,
    *,
    user_id: str,
    tenant_id: str,
    mod_id: str,
    route_identities: Collection[str],
    limit: int = 200,
) -> dict[str, ModelQualityObservation]:
    """Recheck at most 200 recent terminal runs, bounded after SQL owner filtering.

    Empty observations cannot penalize a candidate. Pass rates are fractions in
    [0, 1], derived only from settled independent reviews of one execution route.
    The original authorization and capacity filters still apply.
    Historical snapshots above 1 MiB are unobserved; scan at most 8 MiB/0.5 s.
    """
    samples = {key: [] for key in route_identities if isinstance(key, str) and key}
    if (
        not isinstance(repository, SQLAlchemyAgentRunRepository)
        or not isinstance(user_id, str)
        or not user_id
        or not isinstance(tenant_id, str)
        or not tenant_id
        or not isinstance(mod_id, str)
        or type(limit) is not int
        or limit <= 0
        or not samples
    ):
        return feedback_rates(samples)
    try:
        with repository.transaction(read_only=True) as db:
            records = (
                db.query(AgentRunRecord)
                .filter(
                    AgentRunRecord.user_id == user_id,
                    AgentRunRecord.intent == "xiaox.runtime",
                    AgentRunRecord.status.in_(("completed", "blocked")),
                    func.length(AgentRunRecord.payload_json) <= _MAX_RECORD_BYTES,
                )
                .order_by(AgentRunRecord.updated_at.desc(), AgentRunRecord.run_id.desc())
                .limit(min(limit, 200))
                .yield_per(1)
            )
            remaining_bytes = _MAX_HISTORY_BYTES
            deadline = time.monotonic() + 0.5
            for record in records:
                if time.monotonic() >= deadline:
                    break
                size = len(record.payload_json.encode("utf-8"))
                if size > _MAX_RECORD_BYTES:
                    continue
                if size > remaining_bytes:
                    break
                remaining_bytes -= size
                try:
                    run = repository._record_to_run(record)
                    if (
                        run is None
                        or (run.run_id, run.user_id, run.intent, run.status)
                        != (record.run_id, user_id, record.intent, record.status)
                        or tenant_id_of_run(run) != tenant_id
                        or mod_id_of_run(run) != mod_id
                    ):
                        continue
                    outcome = _run_outcome(run)
                except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
                    continue  # Malformed historical evidence is unobserved, not a failed task.
                if outcome is not None and outcome[0] in samples:
                    samples[outcome[0]].append(outcome[1])
    except SQLAlchemyError as exc:
        logger.warning("model goal feedback unavailable (%s)", type(exc).__name__)
        samples = {key: [] for key in samples}
    return feedback_rates(samples)


from dataclasses import dataclass, replace

from app.application.market_llm.protocols import PreparedChatRoute
from app.application.market_llm.routing import FailoverDiscovery
from app.infrastructure.llm.model_router import RoutingRequest, get_model_router
from app.infrastructure.xiaox.policy import (
    RuntimePolicyError,
    RuntimeSettings,
    qualification_host_identity,
    qualification_refresh_due,
    read_qualification_attempt,
)


@dataclass(frozen=True)
class RoutingScope:
    """Host-bound scope for reading original task outcomes, never model authority."""

    repository: AgentRunRepository
    tenant_id: str
    mod_id: str


def _route_setup_unavailable(settings: RuntimeSettings, attempt: dict[str, Any]) -> bool:
    """Exclude a bound failed setup without resolving or replaying its original request."""
    route = settings.route
    assert route is not None
    if (
        attempt.get("route_identity") != route.identity
        or attempt.get("host_identity") != qualification_host_identity()
    ):
        return False
    # The journal belongs to this account, model configuration and host. A pending
    # qualification request is not a business run, and excluding its route from
    # NEW tasks neither proves its outcome nor releases its original wallet hold.
    return bool(attempt.get("pending_request_id")) or (
        attempt.get("state") == "failed"
        and attempt.get("error_code")
        in {
            "runtime_model_quota_exhausted",
            "runtime_model_account_overdue",
            "runtime_model_request_conflict",
            "runtime_model_rate_limited",
            "runtime_model_gateway_unavailable",
            "runtime_qualification_receipt_pending",
            "runtime_qualification_receipt_unknown",
        }
    )


def account_task_routes(
    owner: str,
    settings: RuntimeSettings,
    prepared: PreparedChatRoute,
    previous: dict[str, Any] | None,
    routing_request: RoutingRequest | None = None,
    routing_scope: RoutingScope | None = None,
    *, diagnostic: bool = False,
) -> RuntimeSettings:
    """Freeze exact same-account candidates before business execution."""
    from app.application.agent_runtime.configuration import (
        RuntimeSetupError,
        _account_runtime_inputs,
        httpx_sync_client,
    )

    route = settings.route
    assert route is not None and settings.qualification_file is not None
    if route.key_source != "platform":
        return settings
    fallbacks = []
    if previous is not None:
        frozen = previous.get("fallback_routes", [])
        if (
            not isinstance(frozen, list)
            or len(frozen) > 2
            or any(not isinstance(item, dict) for item in frozen)
        ):
            raise RuntimeSetupError("runtime_changed", "原任务备用路由记录无效。")
        for identity in frozen:
            candidate, _, _, _ = _account_runtime_inputs(owner, identity)
            if diagnostic:
                candidate.require_qualified()
            fallbacks.append(candidate)
        return replace(settings, authorized_fallbacks=tuple(fallbacks))

    router = get_model_router()
    # Explicit account choices remain exact. Recovered tasks above keep their
    # original authorization even after a configuration switch changes.
    if not router.enabled:
        return settings
    unavailable = False
    if diagnostic:
        attempt = read_qualification_attempt(
            settings.qualification_file.with_name("setup-attempt.json"), settings.qualification_file
        )
        unavailable = _route_setup_unavailable(settings, attempt)
        if not attempt:
            # An upgrade invalidates a PASS, but it does not top up the provider
            # or settle a pending hold. Only use the last same-account refusal to
            # prefer another route, never as a certificate or as permission to retry.
            archive = settings.qualification_file.parent.parent
            last = max(
                (p for p in archive.glob("*/setup-attempt.json") if not p.is_symlink() and not p.parent.is_symlink()),
                key=lambda p: p.stat().st_mtime_ns, default=None,
            )
            if last:
                prior = read_qualification_attempt(last, last.with_name("qualification.json"))
                unavailable = prior.get("route_identity") == route.identity and (
                    bool(prior.get("pending_request_id"))
                    or prior.get("error_code") in {"runtime_model_quota_exhausted", "runtime_model_account_overdue"}
                )
    cold = None
    primary_fallbacks: list[RuntimeSettings] = []
    discovery = FailoverDiscovery(
        prepared.connection,
        lambda: discovery._fetch("/api/llm/catalog"),
        httpx_sync_client,
        {"provider": prepared.route[0], "model": prepared.route[1]},
        prefer_platform=unavailable,
    )
    for candidate_choice in discovery.candidates(*prepared.route):
        if candidate_choice == prepared.route:
            continue
        try:
            candidate, _, _, _ = _account_runtime_inputs(owner, selected_candidate=candidate_choice)
            assert candidate.route is not None and candidate.qualification_file is not None
            if diagnostic:
                attempt_path = candidate.qualification_file.with_name("setup-attempt.json")
                if attempt_path.exists():
                    attempt = read_qualification_attempt(attempt_path, candidate.qualification_file)
                    if _route_setup_unavailable(candidate, attempt):
                        continue
                if unavailable and not attempt_path.exists() and cold is None:
                    # Stage a cold route for the explicit diagnostic only.
                    replace(settings, authorized_fallbacks=(candidate,))
                    if not routing_request or router.fits_task_budget(routing_request, candidate.route):
                        cold = candidate
                candidate.require_qualified()
                if routing_request is not None:
                    candidate.require_capabilities(routing_request.required_capabilities)
                if attempt_path.exists() and qualification_refresh_due(attempt):
                    continue
            try:
                replace(settings, authorized_fallbacks=(*primary_fallbacks, candidate))
                primary_fallbacks.append(candidate)
            except RuntimePolicyError:
                if routing_request is None:
                    raise
                # A smaller qualified route can be a primary, even though it
                # cannot safely replace the larger route mid-task. Validate the
                # reverse direction with the same account/runtime constraints.
                replace(candidate, authorized_fallbacks=(settings,))
        except (RuntimeSetupError, RuntimePolicyError):
            continue
        fallbacks.append(candidate)
        if len(fallbacks) == 2:
            break
    if not fallbacks:
        return cold or settings
    if unavailable:
        # Even a previous PASS cannot make a currently unsettled setup healthy.
        # Only the candidate list for this independent new task changes.
        candidates = fallbacks
    else:
        if diagnostic:
            try:
                settings.require_qualified()
            except RuntimePolicyError:
                return replace(settings, authorized_fallbacks=tuple(primary_fallbacks))
        if routing_request is None:
            return replace(settings, authorized_fallbacks=tuple(primary_fallbacks))
        candidates = [settings, *fallbacks]

    if routing_request is None:
        selected = candidates[0]
    else:
        quality_scores = {}
        if routing_scope is not None:
            observations = model_quality_feedback(
                routing_scope.repository,
                user_id=owner,
                tenant_id=routing_scope.tenant_id,
                mod_id=routing_scope.mod_id,
                route_identities=[
                    candidate.route.identity for candidate in candidates if candidate.route
                ],
            )
            quality_scores = {
                identity: observation["pass_rate"]
                for identity, observation in observations.items()
                if observation["observed"]
                and observation["samples"] >= 5
                and observation["pass_rate"] is not None
            }
        select = router.select_qualified if diagnostic else router.select_authorized
        selected = select(
            routing_request, candidates, quality_scores=quality_scores
        )
    compatible: list[RuntimeSettings] = []
    for candidate in candidates:
        if candidate is selected:
            continue
        try:
            if routing_request is not None:
                if diagnostic:
                    candidate.require_capabilities(routing_request.required_capabilities)
                assert candidate.route is not None
                if not router.fits_task_budget(routing_request, candidate.route):
                    continue
            replace(selected, authorized_fallbacks=(*compatible, candidate))
        except RuntimePolicyError:
            continue
        compatible.append(candidate)
    return replace(selected, authorized_fallbacks=tuple(compatible))
