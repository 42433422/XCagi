"""Read observed goal outcomes from the original SQL runs; never grant model access.

These are task-outcome associations, not causal model-quality measurements. The
caller supplies trusted account/tenant/Mod scope and authorized routes.
No model request, new ledger, or background work is created by this query.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from typing import Any, NotRequired, TypedDict

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from xcagi_core import (
    feedback_evidence,
    feedback_identity,
    feedback_outcome,
    feedback_rates,
    feedback_scores,
    model_receipt_status,
    model_routes_match,
    route_setup_unavailable,
)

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
    _current_rows,
    _review_snapshot,
    file_citation_catalogue,
    report_intact,
    resolve_file_citations,
    verbatim_blocks,
)
from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
from app.db.models.agent import AgentRunRecord
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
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
_ROUTE_COOLDOWN_SECONDS = 300


class ModelQualityObservation(TypedDict):
    samples: int
    pass_rate: float | None
    observed: bool
    cooling: NotRequired[bool]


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
    evidence = feedback_evidence(
        metadata, job, report, run.status, run.metadata.get(INVENTORY_KEY), VERIFIER_VERSION, canonical_digest
    )
    if evidence is None:
        return None
    route, positive, has_inventory, raw = evidence
    contract = run.metadata["runtime_goal_contract"]
    if has_inventory or contract.get("obligations"):
        require_goal_inventory(run)
    rows = _current_rows(metadata)
    if not all(map(receipt_verified, rows)):
        return None
    output = job.get("output")
    if not isinstance(output, str) or not output.strip() or not report_intact(report):
        return None
    identity, snapshot = _review_snapshot(run, rows, output)
    if not feedback_identity(job, report, identity):
        return None
    if not _recorded_review(metadata, job, report, contract, snapshot, output, raw):
        return None
    coverage = goal_report_coverage(contract, rows, output, snapshot["answers"], report)
    review = report.get("review")
    observed = feedback_outcome(
        positive, coverage, review, lambda: valid_compensation_review(review, contract, snapshot, output)
    )
    return None if observed is None else (route, observed)


def _route_availability(key, call) -> bool | None:
    """A health signal for a different task never releases or retries this request."""
    if call.get("state") == "completed":
        if call.get("model_identity_verified") is True and call.get("gateway_attempts_verified") is True:
            return True
        return None
    diagnostic = call.get("diagnostic") or {}
    if diagnostic.get("output_started") is not False or any(
        call.get(k) for k in ("observed_model", "provider_response_id", "provider_response_digest")
    ):
        return None
    kind, status = diagnostic.get("failure_kind"), diagnostic.get("http_status")
    if (kind, status) == ("usage_unsettled", 409) and call.get("state") == "unknown":
        return False
    if (call.get("state") != "failed" or diagnostic.get("outcome") != "not_started"
            or call.get("cost_units") != 0 or (call.get("usage") or {}).get("total_tokens") != 0):
        return None
    if (kind, status) in {("model_quota_exhausted", 429), ("model_plan_unavailable", 403)}:
        return False
    if (kind, status) == ("model_request_released", 409):
        proof = call.get("reconciled_rejection")
        if (call.get("gateway_receipt_state") == "failed" and isinstance(proof, dict)
                and len(proof) == 3 and model_receipt_status(proof, key) == ("failed", True)):
            return False
    return None


def _observe_routes(run, candidates, now, latest):
    metadata = run.metadata
    runtime = metadata.get("xiaox_runtime") or {}
    config = runtime.get("runtime_config") or {}
    routes = metadata.get("runtime_authorized_model_routes")
    if (metadata.get("runtime_type") != "xiaox" or config.get("key_source") != "platform"
            or not isinstance(routes, list) or not 1 <= len(routes) <= 3
            or not model_routes_match(metadata, routes)):
        return
    for key, call in (runtime.get("model_requests") or {}).items():
        route = call.get("route_identity")
        started = call.get("started_at")
        if (route not in candidates or route not in routes or call.get("purpose") != "execution"
                or call.get("gateway_kind") != "market" or type(started) not in (float, int)
                or not now - _ROUTE_COOLDOWN_SECONDS < started <= now):
            continue
        ready = _route_availability(key, call)
        # A late receipt can update the SQL row long after a newer success.
        if ready is not None and (route not in latest or (started, ready) > latest[route]):
            latest[route] = (started, ready)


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
    Availability is tracked separately, by request start time, never as a failed goal.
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
    latest: dict[str, tuple[float, bool]] = {}
    now = time.time()
    try:
        with repository.transaction(read_only=True) as db:
            records = (
                db.query(AgentRunRecord)
                .filter(
                    AgentRunRecord.user_id == user_id,
                    AgentRunRecord.intent == "xiaox.runtime",
                    AgentRunRecord.status.in_(("completed", "blocked", "failed")),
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
                    _observe_routes(run, samples, now, latest)
                    if run.status == "failed":
                        continue
                    outcome = _run_outcome(run)
                except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
                    continue  # Malformed historical evidence is unobserved, not a failed task.
                if outcome is not None and outcome[0] in samples:
                    samples[outcome[0]].append(outcome[1])
    except SQLAlchemyError as exc:
        logger.warning("model goal feedback unavailable (%s)", type(exc).__name__)
        return feedback_rates({key: [] for key in samples})
    observations = feedback_rates(samples)
    for route, (_, ready) in latest.items():
        if not ready:
            observations[route]["cooling"] = True
    return observations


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


def _available_candidates(router, request, candidates, observations):
    """Preserve named selections and keep the original set if no healthy route fits."""
    cooling = {key for key, row in observations.items() if row.get("cooling") is True}
    if not cooling or len(candidates) == 1:
        return candidates
    preferred = router.route(request).model_name
    available = []
    for candidate in candidates:
        route = candidate.route
        if route.identity in cooling:
            if preferred in (route.model, route.response_model) or route.model == f"{route.provider_id}/{preferred}":
                return candidates
            continue
        if not router.fits_task_budget(request, route):
            continue
        if request.required_capabilities:
            try:
                candidate.require_capabilities(request.required_capabilities)
            except RuntimePolicyError:
                continue
        available.append(candidate)
    return available or candidates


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
        unavailable = route_setup_unavailable(attempt, route.identity, qualification_host_identity)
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
                unavailable = route_setup_unavailable(prior, route.identity, None)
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
                    if route_setup_unavailable(attempt, candidate.route.identity, qualification_host_identity):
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
            if not diagnostic:
                candidates = _available_candidates(router, routing_request, candidates, observations)
            quality_scores = feedback_scores(observations)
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
