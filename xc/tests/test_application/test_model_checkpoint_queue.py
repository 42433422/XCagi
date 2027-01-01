"""A lost host-model reply waits on its original receipt across real SQL worker claims."""

import copy
import json
from dataclasses import replace

import httpx
import pytest

from app.application.agent_runtime.goal_admission import INVENTORY_KEY
from app.application.agent_runtime.goal_verification_task import enqueue_pending_goal_verifications
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.application.market_llm.protocols import Connection
from app.infrastructure.xiaox.receipt_projection import refresh_xiaox_receipts
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.fixtures.xiaox_qualification import synthetic_qualification
from tests.test_application.test_model_original_receipt_reconciliation import (
    _mock_reads,
    _original_billing_receipt,
)


def _interrupt_saved_legacy_extraction(state, monkeypatch):
    """Recreate an older coordinator's persisted pre-delivery contract and original POST."""
    from fastapi.testclient import TestClient

    from app.application.agent_runtime import goal_admission
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.infrastructure.xiaox import lifecycle
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.model_gateway import MODEL_PATH

    create = XiaoxBindingStore.create
    token = []

    def save_token(store, *args, **kwargs):
        grant = create(store, *args, **kwargs)
        token.append(grant.model_token)
        return grant

    def legacy_goal(binding, *, history=None, repository=None):
        return goal_admission.RuntimeGoal(build_goal_contract(binding.run, history=history))

    def start_legacy_phase(metadata):
        original_check(metadata)
        app = state.servers[-1]
        store, run_id = app.state.xiaox_binding_store, app.state.xiaox_run_id
        binding = store.update(run_id, goal_admission.prepare_goal_inventory)
        job = binding.run.metadata[INVENTORY_KEY]
        with TestClient(app) as client:
            reply = client.post(
                MODEL_PATH,
                headers={
                    "authorization": "Bearer " + token[-1],
                    goal_admission.INVENTORY_HEADER: job["job_id"],
                },
                json={"model": state.settings.route.model, **job["request"]},
            )
        assert reply.status_code == 502
        raise TimeoutError("legacy coordinator did not receive the original inventory response")

    original_check = lifecycle.require_settled_runtime_attempt
    monkeypatch.setattr(XiaoxBindingStore, "create", save_token)
    monkeypatch.setattr(goal_admission, "prepare_runtime_goal", legacy_goal)
    monkeypatch.setattr(lifecycle, "require_settled_runtime_attempt", start_legacy_phase)


@pytest.mark.parametrize(
    ("lost_phase", "outcome"),
    [
        ("extract_original_goal_obligations", "completed"),
        ("verify_runtime_goal", "completed"),
        ("verify_runtime_goal", "rejected"),
        ("verify_runtime_goal", "incomplete"),
    ],
)
def test_worker_resumes_only_after_original_checkpoint_response(
    dynamic_chat_runtime, monkeypatch, lost_phase, outcome
):
    state = dynamic_chat_runtime
    route = replace(
        state.settings.route,
        model="enterprise/local-agent",
        provider_id="enterprise",
        gateway_kind="market",
        credential="fixture-session",
        route_token="fixture-route",
        config_revision="rev-1",
        key_source="platform",
    )
    state.settings = replace(state.settings, route=route)
    qualification = state.settings.qualification_file
    qualification.write_text(json.dumps(synthetic_qualification(route, qualification.parent)))
    state.script = lambda _binding, _message: "库存表示当前持有的货物数量。"
    state.inventory_kind = "reply"

    def review(prompt):
        from tests.fixtures.xiaox_goal_review import cite_review_sources

        report = fixture_goal_review(prompt, kind="reply")
        return (
            cite_review_sources(report, prompt["source_batch"])
            if prompt.get("source_batch")
            else report
        )

    state.review = review
    posted = []
    lost = {}

    def decorate(request, phase, payload):
        # Attach the original receipt before the fixture encodes JSON or a Responses stream.
        key = request.headers["idempotency-key"]
        posted.append((phase, key))
        payload.update(
            model=route.response_model, xcagi=_original_billing_receipt(key, payload["usage"])
        )
        headers = {"X-XCMax-Upstream-Attempts": "1", "X-XCMax-Upstream-Fallbacks": "0"}
        if phase == lost_phase:
            assert not lost, "the worker submitted the original checkpoint twice"
            lost.update(client_request_id=key, state="completed", response=payload, headers=headers)
            raise httpx.ReadTimeout("original response lost", request=request)
        return headers

    state.decorate_model_response = decorate
    response = state.client.post(
        "/api/agent/runs",
        json={"message": "请解释库存的含义", "request_id": f"host-model-{lost_phase}-{outcome}"},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["run_id"]
    if lost_phase == "verify_runtime_goal":
        # Only historical runs without a pinned receipt basis ran an independent review.
        saved = state.repository.get(run_id)
        saved.metadata.pop("runtime_completion_basis")
        state.repository.save(saved)
    with monkeypatch.context() as initial:
        if lost_phase == "extract_original_goal_obligations":
            _interrupt_saved_legacy_extraction(state, initial)
        stopped = state.drain(run_id)
    assert lost, (
        stopped.status,
        stopped.error,
        str(stopped.final_output),
        str(state.queue.get(run_id)),
    )
    checkpoint = stopped.final_output["xiaox_result"]
    assert checkpoint.get("pending_model_checkpoint") == lost["client_request_id"], checkpoint
    assert checkpoint["retryable"] is False
    assert state.queue.get(run_id).state == stopped.status == "blocked"
    assert enqueue_pending_goal_verifications(repository=state.repository) == 0

    reads = []

    def read(request):
        assert request.method == "GET" and request.url.path.endswith(
            "/" + lost["client_request_id"]
        )
        reads.append(request.url.path)
        if outcome == "rejected":
            return httpx.Response(
                200,
                json={
                    "client_request_id": lost["client_request_id"],
                    "state": "completed",
                    "rejection": {
                        "code": "CODEX_UPSTREAM_CONTEXT_LIMIT",
                        "model": "local-agent",
                        "provider": "enterprise",
                        "response_model": route.response_model,
                        "key_source": "platform",
                        "config_revision": "rev-1",
                        "billing_status": "released",
                    },
                },
            )
        return httpx.Response(
            200, json={**lost, "response": {**lost["response"], "status": outcome}}
        )

    with monkeypatch.context() as scoped:
        _mock_reads(
            scoped,
            read,
            connection=lambda owner: Connection(
                route.base_url.removesuffix("/v1"), "fixture-session", None, 5
            ),
        )
        settled = refresh_xiaox_receipts(stopped, repository=state.repository)
        refresh_xiaox_receipts(settled, repository=state.repository)
    assert len(reads) == 1
    if outcome != "completed":
        result = settled.final_output["xiaox_result"]
        assert result.get("settled_model_checkpoint") == lost["client_request_id"], result
        assert not result.get("pending_model_checkpoint") and not result["retryable"]
        assert result["exit_status"] == "model_checkpoint_failed"
        assert result["error_code"] == (
            "model_input_over_budget" if outcome == "rejected" else "model_checkpoint_failed"
        )
        assert state.queue.get(run_id).state == settled.status == "blocked"
        assert enqueue_pending_goal_verifications(repository=state.repository) == 0
        assert [phase for phase, _ in posted].count(lost_phase) == 1
        return
    job_key = INVENTORY_KEY if lost_phase == "extract_original_goal_obligations" else JOB_KEY
    job_id = settled.metadata[job_key]["job_id"]
    with monkeypatch.context() as clock:
        if job_key == JOB_KEY:
            from types import SimpleNamespace

            from app.application.agent_runtime import goal_verification_task

            due = settled.metadata[JOB_KEY]["next_attempt_at"]
            clock.setattr(goal_verification_task, "time", SimpleNamespace(time=lambda: due - 1))
            assert enqueue_pending_goal_verifications(repository=state.repository) == 0
            clock.setattr(goal_verification_task, "time", SimpleNamespace(time=lambda: due + 1))
        assert enqueue_pending_goal_verifications(repository=state.repository) == 1
        assert enqueue_pending_goal_verifications(repository=state.repository) == 0
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.infrastructure.xiaox.model_checkpoint import queued_checkpoint_source

    queued = state.repository.get(run_id)
    assert queued.metadata[job_key]["job_id"] == job_id
    verification_only = job_key == JOB_KEY
    assert queued_checkpoint_source(queued, verification_only=verification_only)
    missing = copy.deepcopy(queued)
    missing.metadata.pop(job_key)
    drifted = copy.deepcopy(queued)
    drifted.metadata["_xiaox_queued_request"]["request_key"] = "unrelated"
    wrong_mode = queued
    if not verification_only:
        wrong_mode = copy.deepcopy(queued)
        wrong_mode.metadata["runtime_goal_contract"]["request"]["review_at_delivery"] = True
    for changed in (missing, drifted, wrong_mode):
        with pytest.raises(XiaoxBindingError):
            queued_checkpoint_source(changed, verification_only=False)
    finished = state.drain(run_id)
    assert finished.status == "completed", finished.final_output["xiaox_result"]
    if lost_phase == "extract_original_goal_obligations":
        assert finished.metadata[INVENTORY_KEY]["state"] == "frozen"
        assert finished.metadata[INVENTORY_KEY]["job_id"] == job_id
        assert [phase for phase, _ in posted] == [
            lost_phase,
            "review_original_goal_obligations",
        ]
    assert state.queue.get(run_id).state == "succeeded"
    assert not finished.tool_calls
    assert [phase for phase, _ in posted].count(lost_phase) == 1
    assert (
        len([call for call in finished.llm_calls if call.call_id == lost["client_request_id"]]) == 1
    )


@pytest.mark.parametrize("broken", ["runtime_attempt", "lifecycle", "progress"])
def test_malformed_original_evidence_cannot_release_review(broken):
    from types import SimpleNamespace

    from app.infrastructure.xiaox.model_checkpoint import settled_model_checkpoint

    call = {"purpose": "verification", "gateway_kind": "market", "receipt_endpoint": "fixture"}
    job = {"batch_checkpoint": {}, "progress": {"batch_id": "batch-0"}}
    call["verification_batch_id"] = "batch-0"
    runtime = {"runtime_attempt": {"turn_id": "original"}, "model_requests": {"id": call}}
    if broken == "progress":
        runtime.pop("runtime_attempt")
        job[broken] = "invalid"
    else:
        runtime[broken] = "invalid"
    parent = SimpleNamespace(
        metadata={"xiaox_runtime": runtime, JOB_KEY: job},
        final_output={"xiaox_result": {"pending_model_checkpoint": "id"}},
    )
    with pytest.raises(AttributeError, match="get"):
        settled_model_checkpoint(parent, [], "id")


@pytest.mark.parametrize("field", ["_xiaox_queued_request", "runtime_requests", JOB_KEY])
def test_damaged_queue_mapping_cannot_become_an_unmarked_wakeup(field):
    from types import SimpleNamespace

    from app.infrastructure.xiaox.model_checkpoint import queued_checkpoint_source

    pin = {"model_checkpoint_request_id": "original", "state": "queued"}
    meta = {
        "_xiaox_queued_request": {**pin, "request_key": "key"},
        "runtime_current_request_key": "key",
        "runtime_requests": {"key": {**pin, "source": "independent_goal_verification", "digest": "job"}},
        JOB_KEY: {"job_id": "job"},
    }
    parent = SimpleNamespace(metadata=meta)
    assert queued_checkpoint_source(parent, verification_only=True) == "independent_goal_verification"
    meta[field] = "damaged"
    with pytest.raises(AttributeError, match="get"):
        queued_checkpoint_source(parent, verification_only=True)


def test_damaged_recovery_count_and_terminal_evidence_fail_only_when_consulted():
    from types import SimpleNamespace

    from app.infrastructure.xiaox.model_checkpoint import (
        checkpoint_recovery_exhausted,
        record_checkpoint_rejection,
    )

    call = {"purpose": "verification", "state": "failed", "reconciled_response": "damaged"}
    parent = SimpleNamespace(
        status="blocked",
        metadata={JOB_KEY: "damaged", "xiaox_runtime": {"model_requests": {"id": call}}},
        final_output={"xiaox_result": {"pending_model_checkpoint": "id"}},
    )
    with pytest.raises(AttributeError, match="get"):
        checkpoint_recovery_exhausted(parent, "id")
    record_checkpoint_rejection(parent, "id", call)
    call["gateway_receipt_state"] = "completed"
    with pytest.raises(AttributeError, match="get"):
        record_checkpoint_rejection(parent, "id", call)
    assert parent.final_output["xiaox_result"] == {"pending_model_checkpoint": "id"}


@pytest.mark.parametrize("outcome", ["failed", "quota"])
def test_market_release_requeues_original_undelivered_turn(dynamic_chat_runtime, monkeypatch, outcome):
    from fastapi.testclient import TestClient

    from app.application.ai_chat.queued_chat_delivery import (
        queued_delivery_result,
        reconcile_pending_chat_replies,
    )
    from app.db.models import AIConversation
    from app.infrastructure import xiaox
    from app.infrastructure.xiaox.policy import resume_ready_xiaox_runs
    from app.infrastructure.xiaox.queued_runtime import _latest_queued_turn, model_route_recovery
    from app.infrastructure.xiaox.transport import XiaoxTransportError
    from tests.fixtures.xiaox_http_runtime import use_model_transport
    from tests.fixtures.xiaox_model_gateway import post
    from tests.fixtures.xiaox_runtime import completed
    from tests.test_application.test_xiaox_chat_delivery import (
        chat_history,
        delivery_receipt,
        queue_chat,
    )
    from tests.test_application.test_xiaox_gateway_routes import _fallback_settings

    state = dynamic_chat_runtime
    route = replace(
        state.settings.route, model="enterprise/local-agent", provider_id="enterprise",
        gateway_kind="market", credential="fixture-session", route_token="fixture-route",
        config_revision="rev-1", key_source="platform",
    )
    state.settings = replace(state.settings, route=route)
    qualification = state.settings.qualification_file
    qualification.write_text(json.dumps(synthetic_qualification(route, qualification.parent)))
    backup = _fallback_settings(state)
    state.settings = replace(state.settings, authorized_fallbacks=(backup,))
    state.script = lambda *_: "库存表示当前持有的货物数量。"
    state.inventory_kind = "reply"
    state.review = lambda prompt: fixture_goal_review(prompt, kind="reply")
    state.actor.context["ai_cost_budget_units"] = 10000
    context, queued, ack = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    sent = []

    def unresolved(request):
        sent.append(request.headers["idempotency-key"])
        return httpx.Response(409, json={"detail": {"code": "CODEX_REQUEST_UNRESOLVED", "state": "settling"}})

    async def interrupt(self, *args, **kwargs):
        yield completed(thread_id="dynamic-chat-fixture")[0]
        app = state.servers[-1]
        use_model_transport(app, unresolved)
        with TestClient(app) as client:
            reply = post(client, auth_token=self.config.provider_token, model=route.model)
        assert reply.status_code == 502
        raise XiaoxTransportError("model_gateway_http_502", "provider error")

    with monkeypatch.context() as worker:
        worker.setattr(xiaox.XiaoxTransport, "stream_turn", interrupt)
        worker.setattr(
            "app.infrastructure.xiaox.receipt_projection.read_market_receipt",
            lambda endpoint, key, *args: {"state": "settling", "client_request_id": key},
        )
        stopped = state.drain(run_id)
    assert model_route_recovery(stopped, waiting=True) == (sent[0], backup.route.identity)
    assert model_route_recovery(stopped) is None
    assert queued_delivery_result(stopped, context["turn_id"]) == (None, False)
    assert state.queue.get(run_id).state == "unknown"
    assert len(sent) == 1
    expired = copy.deepcopy(stopped)
    expired.metadata["xiaox_runtime"]["model_requests"][sent[0]]["started_at"] -= 121
    assert queued_delivery_result(expired, context["turn_id"])[0]["ok"] is False

    def released(request):
        assert request.method == "GET" and request.url.path.endswith("/" + sent[0])
        if outcome == "quota":
            return httpx.Response(200, json={
                "state": "completed", "client_request_id": sent[0],
                "rejection": {"code": "CODEX_UPSTREAM_QUOTA_EXHAUSTED", "model": "local-agent",
                              "provider": route.provider_id, "response_model": route.response_model,
                              "key_source": route.key_source, "config_revision": route.config_revision,
                              "billing_status": "released"},
            })
        return httpx.Response(200, json={"state": "failed", "client_request_id": sent[0], "retry_safe": True})

    with monkeypatch.context() as scoped:
        _mock_reads(scoped, released, connection=lambda owner: Connection(
            route.base_url.removesuffix("/v1"), "fixture-session", None, 5
        ))
        settled = refresh_xiaox_receipts(stopped, repository=state.repository)
    assert model_route_recovery(settled) == (sent[0], backup.route.identity)
    original = settled.metadata["runtime_current_request_key"]
    for defect in ("delivered", "expired", "cancelled", "route", "output", "calls", "budget", "proof", "portable"):
        invalid = copy.deepcopy(settled)
        meta = invalid.metadata
        native = meta["xiaox_runtime"]
        request = native["model_requests"][sent[0]]
        if defect == "delivered":
            meta["delivery_receipts"] = {original: {"state": "delivered"}}
        elif defect == "expired":
            native["execution_deadline_at"] = 1
        elif defect == "cancelled":
            invalid.status = "cancelled"
        elif defect == "route":
            meta["runtime_authorized_model_routes"].reverse()
        elif defect == "output":
            request["diagnostic"]["output_started"] = True
        elif defect == "calls":
            native["calls"] = {"write": {"state": "unknown"}}
        elif defect == "budget":
            meta["ai_cost_budget_remaining_units"] = 0
        elif defect == "proof":
            request["reconciled_rejection"]["retry_safe"] = False
        else:
            request["portable_fallback"] = False
        assert model_route_recovery(invalid) is None, defect
    with state.actor.factory() as db:
        assert _latest_queued_turn(db, settled)
        recent = db.query(AIConversation).order_by(AIConversation.id.desc()).first()
        db.add(AIConversation(session_id=recent.session_id, user_id=recent.user_id, role="user", content="新问题"))
        db.flush()
        assert not _latest_queued_turn(db, settled)
        db.rollback()
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    finished = state.drain(run_id)
    assert finished.status == "completed", (finished.status, finished.error, finished.final_output)
    assert finished.metadata["runtime_effective_model_route"] == backup.route.identity
    assert state.queue.get(run_id).execution_count == 2
    assert finished.metadata["xiaox_runtime"]["first_failure"] == stopped.metadata["xiaox_runtime"]["first_failure"]
    assert finished.metadata["runtime_requests"][original] == stopped.metadata["runtime_requests"][original]
    reconcile_pending_chat_replies(repository=state.repository)
    delivered = state.repository.get(run_id)
    assert delivery_receipt(delivered, context["turn_id"])["state"] == "delivered"
    history = chat_history(state, context)
    assert history["turn_receipt"]["status"] == "completed"
    assert history["turn_receipt"]["message_id"] == ack["message_ids"][1]
    assert history["turn_receipt"]["message"] == finished.final_output["xiaox_result"]["output"]
