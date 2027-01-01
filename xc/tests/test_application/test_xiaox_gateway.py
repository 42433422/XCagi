"""Exercise real SQL request admission and authority with only runtime I/O replaced."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime import gateway
from app.application.agent_runtime.model_feedback import RoutingScope
from app.infrastructure.llm.model_router import RoutingRequest
from app.infrastructure.xiaox.policy import (
    CODEX_VERSION,
    QUALIFICATION_CHECKS,
    ModelRoute,
    RuntimeSettings,
    qualification_host_identity,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_qualification import synthetic_qualification
from tests.fixtures.xiaox_runtime import setup_gateway as setup_gateway


def _execution_queue(state, monkeypatch=None):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    queue = SQLAlchemyTaskExecutionRepository(session_factory=state.actor.factory)
    if monkeypatch is not None:
        monkeypatch.setattr("app.infrastructure.xiaox.queued_runtime.get_task_execution_repository", lambda: queue)
    return queue


@pytest.mark.parametrize("status", ["queued", "paused"])
def test_parent_insert_audits_initial_state_once_and_keeps_duplicate_identity(
    setup_gateway, status
):
    repository = setup_gateway.repository
    run = AgentRun(user_id=str(setup_gateway.actor.user_id), message="parent", status=status)
    saved, created = repository.create_task_run(run, initial_only=False)
    transitions = [event for event in saved.events if event.event_type == "run.state_changed"]
    assert created and len(transitions) == 1
    assert transitions[0].data["from_status"] is None
    assert transitions[0].data["to_status"] == status
    assert transitions[0].data["sequence"] == 1
    assert transitions[0].data["reason_code"] == "initial_persistence"
    duplicate = AgentRun(user_id=run.user_id, message="duplicate", run_id=run.run_id, status=status)
    replay, created = repository.create_task_run(duplicate, initial_only=False)
    assert not created and replay.to_dict() == saved.to_dict()
    assert duplicate.events == []  # The unique-key rollback removes its uncommitted audit.


def test_parent_queue_rollback_removes_audit_and_allows_same_object_retry(
    setup_gateway, monkeypatch
):
    repository = setup_gateway.repository
    queue = _execution_queue(setup_gateway)
    run = AgentRun(user_id=str(setup_gateway.actor.user_id), message="queued parent")
    assert queue.get(run.run_id) is None  # Initialize the real queue schema before admission.
    enqueue = queue.enqueue_in_session
    rolled_back_ids = []

    def interrupted_enqueue(db, candidate, **kwargs):
        enqueue(db, candidate, **kwargs)
        db.flush()
        rolled_back_ids.extend(
            event.event_id for event in candidate.events if event.event_type == "run.state_changed"
        )
        raise RuntimeError("queue transaction interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue_in_session", interrupted_enqueue)
        with pytest.raises(RuntimeError, match="queue transaction interrupted"):
            repository.create_task_run(run, initial_only=False, queue=queue)
    assert len(rolled_back_ids) == 1
    assert repository.get(run.run_id) is None and queue.get(run.run_id) is None
    assert run.events == []
    saved, created = repository.create_task_run(run, initial_only=False, queue=queue)
    transitions = [event for event in saved.events if event.event_type == "run.state_changed"]
    assert created and len(transitions) == 1
    assert transitions[0].event_id not in rolled_back_ids
    assert transitions[0].data["from_status"] is None
    assert transitions[0].data["to_status"] == "queued"
    assert queue.get(run.run_id).state == "queued"


def test_gateway_admission_preserves_orphaned_original_execution(setup_gateway, monkeypatch):
    from app.infrastructure.xiaox import queued_runtime

    state = setup_gateway
    queue = _execution_queue(state, monkeypatch)
    stage = queued_runtime.stage_queued_request
    retained = {}

    def stage_with_retained_execution(run, *args):
        # Simulate a pre-existing execution without its parent snapshot at admission.
        orphan = AgentRun("historic-owner", "retained execution", run_id=run.run_id)
        queue.enqueue(orphan, requested_by="historic-owner")
        retained["row"] = queue.transition(run.run_id, "paused").to_dict()
        return stage(run, *args)

    monkeypatch.setattr(queued_runtime, "stage_queued_request", stage_with_retained_execution)
    response = asyncio.run(state.invoke(start_queued=True))
    run_id = retained["row"]["run_id"]
    assert queue.get(run_id).to_dict() == retained["row"]
    assert state.repository.get(run_id) is None
    assert response["ok"] is False and response["error_code"] == "runtime_identity_conflict"
    assert state.calls == []


def test_creates_independent_parent_with_private_resume_contract(setup_gateway):
    state = setup_gateway
    state.context.update(ai_cost_budget_units=120, expected_operations=[{"forged": True}])
    events = []
    result = asyncio.run(state.invoke(input_data={"file": "input.csv"}, on_event=events.append))
    parent = state.repository.get(result["run_id"])
    assert parent.intent == "xiaox.runtime" and parent.steps == []
    assert "runtime_expected_operations" not in parent.metadata
    assert parent.metadata["_xiaox_system_prompt"] == "可信服务器员工说明"
    assert parent.metadata["_xiaox_input_data"] == {"file": "input.csv"}
    assert parent.metadata["ai_cost_budget_units"] == 120
    assert "expected_operations" not in parent.metadata["runtime_context"]
    assert (
        parent.metadata["runtime_context"]["_actor_authorization"]
        == state.actor.context["_actor_authorization"]
    )
    assert "runtime_context" not in result and result["nested"] == {"safe": "visible"}
    assert events == [{"method": "fixture", "payload": {"text": "可见"}}]
    config = state.calls[0]["config"]
    assert config.provider_url == "http://127.0.0.1:19113/api/agent-runtime/xiaox"
    assert config.mcp_url.endswith("/api/agent-runtime/xiaox/mcp")
    assert state.calls[0]["runtime_config"]["route_identity"] == state.settings.route.identity
    assert (
        str(state.servers[0].url_path_for("forward_responses"))
        == "/api/agent-runtime/xiaox/responses"
    )
    assert str(state.servers[0].url_path_for("xiaox_mcp")) == "/api/agent-runtime/xiaox/mcp"
    assert state.servers[0].state.xiaox_run_id == parent.run_id


def _forbid_configuration(monkeypatch, reason):
    unavailable = Mock(side_effect=AssertionError(reason))
    monkeypatch.setattr(gateway, "runtime_settings", unavailable)
    monkeypatch.setattr(gateway, "get_account_runtime_settings", unavailable)
    return unavailable


def _account_configuration(state, monkeypatch, *, error=None):
    monkeypatch.delenv("XCAGI_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.setattr(gateway, "runtime_settings", RuntimeSettings)
    configure = Mock(return_value=state.settings, side_effect=error)
    monkeypatch.setattr(gateway, "get_account_runtime_settings", configure)
    return configure


def _assert_account_route(assert_call, state, *, previous):
    assert_call(
        str(state.actor.user_id),
        previous=previous,
        qualify=False,
        task_routing=True,
        routing_request=RoutingRequest(message="请解释库存含义"),
        routing_scope=RoutingScope(state.repository, str(state.context.get("tenant_id") or ""), ""),
    )


def _apply_resume(state, store, run_id, owner):
    from app.infrastructure.xiaox.binding import prepare_xiaox_resume

    command = state.repository.request_task_control(run_id, "resume", requested_by=owner)
    store.update(
        run_id,
        lambda run, _meta: prepare_xiaox_resume(
            run, requested_by=run.user_id, command_id=command.command_id
        ),
    )
    state.repository.mark_task_control(command.command_id, "applied")


def _resume_turn(state, run_id, turn_id, **options):
    context = {**state.context, "turn_id": turn_id}
    return asyncio.run(state.invoke(run_id=run_id, runtime_context=context, **options))


def test_account_configuration_is_resolved_only_after_trusted_identity(setup_gateway, monkeypatch):
    state = setup_gateway
    configure = _account_configuration(state, monkeypatch)
    denied = asyncio.run(
        state.invoke(settings=None, runtime_context={"user_id": state.actor.user_id})
    )
    assert denied["ok"] is False
    configure.assert_not_called()
    result = asyncio.run(state.invoke(settings=None))
    _assert_account_route(configure.assert_called_once_with, state, previous=None)
    parent = state.repository.get(result["run_id"])
    assert parent.metadata["runtime_route"] == state.settings.route.runtime_identity()


def test_explicit_runtime_settings_never_fall_through_to_account_configuration(
    setup_gateway, monkeypatch
):
    configure = Mock(side_effect=AssertionError("explicit settings must be authoritative"))
    monkeypatch.setattr(gateway, "get_account_runtime_settings", configure)
    result = asyncio.run(setup_gateway.invoke(settings=RuntimeSettings()))
    assert result["error_code"] == "runtime_policy_blocked"
    configure.assert_not_called()


def test_account_resume_refreshes_only_the_original_public_route(setup_gateway, monkeypatch):
    state = setup_gateway
    original = asyncio.run(state.invoke())
    configure = _account_configuration(state, monkeypatch)
    resumed = _resume_turn(state, original["run_id"], "resume-account-config", settings=None)
    assert resumed["run_id"] == original["run_id"]
    _assert_account_route(
        configure.assert_called_once_with, state, previous=state.settings.route.runtime_identity()
    )


def test_deployed_policy_only_changes_new_tasks_and_survives_sql_reopen(setup_gateway, monkeypatch):
    from app.application.agent_runtime import instructions
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    state = setup_gateway
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_terminal_metrics.observed_source_sha",
        lambda: "a" * 40,
    )
    original_strategy = instructions.REPLANNING_STRATEGY_PROMPT
    original = asyncio.run(state.invoke())
    repository = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    parent = repository.get(original["run_id"])
    frozen = parent.metadata["runtime_decomposition_policy"]
    prompt = state.calls[-1]["system_prompt"]
    assert parent.metadata["runtime_decomposition_policy_digest"] == canonical_digest(frozen)
    assert parent.metadata["_xiaox_developer_instructions"] == prompt
    assert parent.metadata["runtime_developer_instruction_digest"] == canonical_digest(prompt)
    assert parent.metadata["runtime_replanning_strategy_digest"] == canonical_digest(
        original_strategy
    )
    assert parent.metadata["runtime_planning_source_sha"] == "a" * 40
    candidate = copy.deepcopy(frozen)
    candidate["recommendations"]["granularity"] = (
        "candidate-specific independently reviewed guidance"
    )
    monkeypatch.setattr(instructions, "DECOMPOSITION_POLICY", json.dumps(candidate))
    monkeypatch.setattr(instructions, "REPLANNING_STRATEGY_PROMPT", "new replanning candidate")
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_terminal_metrics.observed_source_sha",
        lambda: "b" * 40,
    )
    resumed = _resume_turn(state, original["run_id"], "policy-resume")
    assert resumed["run_id"] == original["run_id"]
    assert state.calls[-1]["system_prompt"] == prompt
    assert repository.get(original["run_id"]).metadata["runtime_decomposition_policy"] == frozen
    resumed_parent = repository.get(original["run_id"])
    assert resumed_parent.metadata["runtime_replanning_strategy_digest"] == canonical_digest(
        original_strategy
    )
    assert resumed_parent.metadata["runtime_planning_source_sha"] == "a" * 40
    fresh = asyncio.run(
        state.invoke(runtime_context={**state.context, "turn_id": "new-policy-task"})
    )
    assert fresh["run_id"] != original["run_id"]
    assert repository.get(fresh["run_id"]).metadata["runtime_decomposition_policy"] == candidate
    assert candidate["recommendations"]["granularity"] in state.calls[-1]["system_prompt"]
    fresh_parent = repository.get(fresh["run_id"])
    assert fresh_parent.metadata["runtime_replanning_strategy_digest"] == canonical_digest(
        "new replanning candidate"
    )
    assert fresh_parent.metadata["runtime_planning_source_sha"] == "b" * 40
    assert "new replanning candidate" in state.calls[-1]["system_prompt"]


def test_legacy_task_without_policy_does_not_adopt_current_candidate(monkeypatch):
    from app.application.agent_runtime import instructions

    original = AgentRun(user_id="legacy", message="original")
    expected = instructions.goal_instructions("original server instructions")
    monkeypatch.setattr(instructions, "DECOMPOSITION_POLICY", "invalid candidate")
    assert (
        gateway._frozen_developer_instructions(original, "original server instructions") == expected
    )


@pytest.mark.parametrize("field", ["runtime_decomposition_policy", "_xiaox_developer_instructions"])
def test_changed_frozen_policy_or_instructions_block_before_runtime(setup_gateway, field):
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    result = asyncio.run(setup_gateway.invoke())
    parent = setup_gateway.repository.get(result["run_id"])
    if field == "runtime_decomposition_policy":
        parent.metadata[field]["prompt"] = "unreviewed replacement"
    else:
        parent.metadata[field] = "unreviewed replacement"
    with pytest.raises(XiaoxBindingError, match="分解策略或运行指令已变化"):
        gateway._frozen_developer_instructions(parent, "可信服务器员工说明")


@pytest.mark.parametrize(
    "mutation", ["authority", "duplicate", "nonfinite", "unknown", "oversized"]
)
def test_policy_bundle_rejects_authority_fields_and_ambiguous_values(mutation):
    from app.application.agent_runtime import instructions

    bundle = instructions.parse_decomposition_policy(instructions.DECOMPOSITION_POLICY)
    if mutation == "authority":
        bundle["recommendations"]["approved"] = True
    elif mutation == "unknown":
        bundle["budget"] = 100000
    elif mutation == "nonfinite":
        bundle["prompt"] = float("nan")
    elif mutation == "oversized":
        bundle["prompt"] = "a" * 8001
    else:
        bundle = instructions.DECOMPOSITION_POLICY.replace(
            '"protocol":', '"protocol":"forged","protocol":', 1
        )
    with pytest.raises(ValueError):
        instructions.parse_decomposition_policy(bundle)


@pytest.mark.parametrize(
    "code", ["runtime_billing_evidence_missing", "runtime_model_identity_mismatch"]
)
def test_detailed_setup_failure_retains_original_chat_task(setup_gateway, monkeypatch, code):
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.agent_runtime.configuration import RuntimeSetupError

    state = setup_gateway
    original = asyncio.run(state.invoke())
    _account_configuration(state, monkeypatch, error=RuntimeSetupError(code, "验收未通过"))
    blocked = _resume_turn(state, original["run_id"], "failed-resume", settings=None)
    assert blocked["error_code"] == code
    assert blocked["failure_stage"] == "runtime_setup"
    assert (
        runtime_chat_payload(blocked)["runtime_context_update"]["agent_runtime_run_id"]
        == original["run_id"]
    )
    assert len(state.calls) == 1


@pytest.mark.parametrize("deferred", ["paused", "queued"])
def test_deferred_admission_freezes_task_and_trace_before_first_event(
    setup_gateway, monkeypatch, deferred
):
    from app.neuro_bus.tracer import TraceContext

    state = setup_gateway
    _execution_queue(state, monkeypatch)
    with TraceContext("a" * 32, "b" * 16, request_id="initial-request"):
        result = asyncio.run(state.invoke(**{"start_" + deferred: True}))
    assert result["execution_state"] == deferred
    saved = state.repository.get(result["run_id"])
    event_type = "runtime.staged" if deferred == "paused" else "runtime.queued"
    first = next(event for event in saved.events if event.event_type == event_type)
    assert saved.metadata["trace_id"] == first.data["trace_id"] == "a" * 32
    assert first.data["task_id"] == saved.metadata["task_context"]["task_id"]
    assert first.data["run_id"] == saved.run_id
    assert first.data["request_id"] == "initial-request"
    with TraceContext("c" * 32, "d" * 16, request_id="duplicate-request"):
        duplicate = asyncio.run(state.invoke(**{"start_" + deferred: True}))
    assert duplicate["deduplicated"] is True
    assert state.repository.get(saved.run_id).to_dict() == saved.to_dict()
    assert state.calls == [] and state.servers == []


_PAUSED_OPTIONS = {"start_paused": True, "completion_mode": "auto"}


def test_staging_persists_paused_parent_without_grant_server_or_execution(setup_gateway):
    from app.application.agent_task_context import observed_chat_run
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    state = setup_gateway
    receipt = {"turn_id": state.context["turn_id"]}
    token = observed_chat_run.set(receipt)
    try:
        staged = asyncio.run(state.invoke(**_PAUSED_OPTIONS))
        assert receipt.pop("run_id") == staged["run_id"]
        duplicate = asyncio.run(state.invoke(**_PAUSED_OPTIONS))
        assert receipt["run_id"] == staged["run_id"]
    finally:
        observed_chat_run.reset(token)
    assert staged["execution_state"] == "paused" and staged["resume_required"] is True
    assert duplicate["deduplicated"] is True and duplicate["run_id"] == staged["run_id"]
    assert state.calls == [] and state.servers == []
    store = XiaoxBindingStore(state.repository)
    binding = store.get(staged["run_id"])
    assert binding.run.status == "paused" and binding.run.intent == "xiaox.runtime"
    assert binding.metadata["generation"] == 0 and binding.metadata["revoked"] is True
    assert binding.metadata["token_hashes"] == binding.metadata["calls"] == {}
    assert "runtime_goal_contract" not in binding.run.metadata
    assert binding.run.final_output["xiaox_result"]["resume_required"] is True

    # The authenticated control route performs this state transition before
    # resuming the original parent; only that later invocation obtains a grant.
    _apply_resume(state, store, binding.run_id, binding.run.user_id)
    assert store.get(binding.run_id).run.status == "queued"
    result = _resume_turn(state, binding.run_id, "staged-resume", completion_mode="auto")
    assert result["run_id"] == staged["run_id"] and len(state.calls) == 1
    assert store.get(binding.run_id).metadata["generation"] == 1


@pytest.mark.parametrize("marker", ["codex-app-server", None, "invalid"])
def test_unstarted_task_cannot_select_a_second_executor(setup_gateway, marker):
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    state = setup_gateway
    run_id = asyncio.run(state.invoke(**_PAUSED_OPTIONS))["run_id"]
    store = XiaoxBindingStore(state.repository)
    def historical(run, metadata):
        assert metadata["generation"] == 0
        if marker is None:
            run.metadata.pop("runtime_transport")
        else:
            run.metadata["runtime_transport"] = marker

    store.update(run_id, historical)
    _apply_resume(state, store, run_id, str(state.actor.user_id))
    result = _resume_turn(state, run_id, "resume-old", completion_mode="auto")
    if marker == "invalid":
        assert result["error_code"] == "runtime_changed"
        assert not state.calls and not state.servers
        assert store.get(run_id).metadata["generation"] == 0
    else:
        assert state.calls[0]["config"].sampling_limits
        assert store.get(run_id).run.metadata["runtime_transport"] == "xcagi-responses-v1"


def test_same_request_reuses_persisted_result_and_different_content_conflicts(setup_gateway):
    state = setup_gateway
    first = asyncio.run(state.invoke())
    duplicate = asyncio.run(state.invoke())
    assert duplicate["run_id"] == first["run_id"] and duplicate["deduplicated"] is True
    conflict = asyncio.run(state.invoke(task="改成新任务"))
    assert conflict["error_code"] == "request_conflict"
    assert len(state.calls) == 1


@pytest.mark.parametrize("resume", [False, True])
def test_replay_and_conflict_do_not_load_configuration_when_qualification_is_missing(
    setup_gateway, monkeypatch, resume
):
    state = setup_gateway
    first = asyncio.run(state.invoke())
    state.settings.qualification_file.unlink()
    unavailable = _forbid_configuration(monkeypatch, "read-only replay must not resolve or qualify")
    options = {"settings": None, "run_id": first["run_id"] if resume else None}
    replay = asyncio.run(state.invoke(**options))
    assert replay == {**first, "deduplicated": True}
    conflict = asyncio.run(state.invoke(task="不同任务内容", **options))
    assert conflict["error_code"] == "request_conflict"
    unavailable.assert_not_called()
    assert len(state.calls) == 1


def test_paused_account_task_resumes_without_qualification(
    setup_gateway, monkeypatch
):
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    state = setup_gateway
    state.settings.qualification_file.unlink()
    configure = _account_configuration(state, monkeypatch)
    staged = asyncio.run(state.invoke(settings=None, start_paused=True))
    assert staged["execution_state"] == "paused"
    _assert_account_route(configure.assert_called_once_with, state, previous=None)
    parent = state.repository.get(staged["run_id"])
    original = state.settings.route.runtime_identity()
    assert parent.metadata["runtime_route"] == original
    assert state.calls == state.servers == []
    _apply_resume(state, XiaoxBindingStore(state.repository), parent.run_id, parent.user_id)
    assert state.repository.get(parent.run_id).status == "queued"
    resumed = _resume_turn(state, parent.run_id, "start-paused-task", settings=None)
    _assert_account_route(configure.assert_called_with, state, previous=original)
    assert resumed["run_id"] == parent.run_id and len(state.calls) == 1
    assert state.calls[0]["runtime_config"]["route_identity"] == original["route_identity"]


def test_concurrent_duplicate_cannot_start_another_turn(setup_gateway):
    state = setup_gateway

    async def scenario():
        state.entered, state.release = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(state.invoke())
        await state.entered.wait()
        duplicate = await state.invoke()
        state.release.set()
        return await first, duplicate

    first, duplicate = asyncio.run(scenario())
    assert duplicate["run_id"] == first["run_id"]
    assert duplicate["exit_status"] == "runtime_request_in_progress" and duplicate["deduplicated"]
    assert len(state.calls) == 1


def _replay_answer(state, first, turn_id, task, **options):
    options.update(
        run_id=first["run_id"],
        runtime_context={**state.context, "turn_id": turn_id},
        task=task,
        answer_to_waiting_input=True,
    )
    return asyncio.run(state.invoke(**options)), asyncio.run(state.invoke(**options))


def test_resume_retains_parent_and_deduplicates_new_answer(setup_gateway):
    state = setup_gateway
    first = asyncio.run(state.invoke(allowed_actions=["stock.query"]))
    resumed, duplicate = _replay_answer(state, first, "answer-two", "上个月")
    assert resumed["run_id"] == first["run_id"] == duplicate["run_id"]
    assert duplicate["deduplicated"] and len(state.calls) == 2
    assert state.calls[-1]["allowed_actions"] == ["stock.query"]
    assert state.calls[-1]["answer_to_waiting_input"] is True
    assert state.repository.get(first["run_id"]).metadata["_xiaox_input_data"] is None


def test_goal_contract_ignores_context_injection_and_preserves_original_request(setup_gateway):
    state = setup_gateway
    state.context.update(
        runtime_goal_contract={"forged": True},
        runtime_goal_digest="forged",
        runtime_goal_verification={"accepted": True},
    )
    result = asyncio.run(state.invoke(completion_mode="auto"))
    parent = state.repository.get(result["run_id"])
    contract = parent.metadata["runtime_goal_contract"]
    assert contract["request"]["text"] == parent.message
    assert parent.metadata["runtime_goal_digest"] == contract["digest"]
    assert "runtime_goal_contract" not in parent.metadata["runtime_context"]
    assert "runtime_goal_verification" not in parent.metadata["runtime_context"]
    assert "capability_describe" in state.calls[0]["system_prompt"]
    assert "execute_plan" not in state.calls[0]["system_prompt"]


def test_duplicate_answer_preserves_goal_and_deduplicates_same_parent(setup_gateway):
    state = setup_gateway
    state.waiting_question = "查询哪种产品？"
    first = asyncio.run(state.invoke(completion_mode="auto"))
    contract = state.repository.get(first["run_id"]).metadata["runtime_goal_contract"]
    resumed, duplicate = _replay_answer(
        state, first, "new-user-answer", "fixture 产品", completion_mode="auto"
    )
    assert resumed["run_id"] == duplicate["run_id"] == first["run_id"]
    assert duplicate["deduplicated"] is True and len(state.calls) == 2
    assert state.repository.get(first["run_id"]).metadata["runtime_goal_contract"] == contract


def test_host_tampering_with_original_goal_invalidates_resume(setup_gateway):
    state = setup_gateway
    first = asyncio.run(state.invoke())
    parent = state.repository.get(first["run_id"])
    parent.message = "伪造新目标"
    state.repository.save(parent)
    result = _resume_turn(state, parent.run_id, "tampered")
    assert result["error_code"] == "goal_changed" and len(state.calls) == 1


@pytest.mark.parametrize(
    "change,code",
    [
        ({"system_prompt": "不同的服务器指令"}, "runtime_changed"),
        ({"completion_mode": "business"}, "runtime_changed"),
        ({"allowed_actions": ["stock.write"]}, "owner_changed"),
    ],
)
def test_resume_cannot_change_pinned_runtime_contract(setup_gateway, change, code):
    state = setup_gateway
    first = asyncio.run(state.invoke(allowed_actions=["stock.query"]))
    result = _resume_turn(state, first["run_id"], "answer-two", **change)
    assert result["error_code"] == code and len(state.calls) == 1


def test_employee_gate_contract_cannot_disappear_on_resume(setup_gateway):
    state = setup_gateway
    gate = lambda *_args: {"ok": True}
    state.context.update(
        employee_id="stock-employee",
        _employee_gate_contract="original-hash",
        workspace_root="/workspace/employee",
    )
    first = asyncio.run(state.invoke(gate=gate))
    context = {**state.context, "turn_id": "answer-two"}
    result = asyncio.run(state.invoke(run_id=first["run_id"], runtime_context=context))
    assert result["error_code"] == "gate_required"
    context["_employee_gate_contract"] = "changed-hash"
    result = asyncio.run(state.invoke(run_id=first["run_id"], runtime_context=context, gate=gate))
    assert result["error_code"] == "owner_changed" and len(state.calls) == 1


def test_new_employee_parent_links_original_task_without_sharing_business_plan(setup_gateway):
    state = setup_gateway
    ancestor = AgentRun(user_id=str(state.actor.user_id), message="原业务计划")
    ancestor.metadata["runtime_context"] = copy.deepcopy(state.actor.context)
    state.repository.save(ancestor)
    state.context.update(
        parent_run_id=ancestor.run_id,
        employee_id="stock-employee",
        _employee_gate_contract="server-contract",
        workspace_root="/workspace/employee",
    )
    result = asyncio.run(state.invoke(gate=lambda *_args: {"ok": True}))
    parent = state.repository.get(result["run_id"])
    assert parent.steps == [] and "plan" not in parent.metadata
    assert parent.metadata["task_context"]["parent_run_id"] == ancestor.run_id
    assert parent.metadata["task_context"]["root_run_id"] == ancestor.run_id
    for key in ("step_id", "node_id", "employee_id"):
        wrong = dict(state.context, turn_id="followup", **{key: "unrelated"})
        denied = asyncio.run(state.invoke(
            run_id=parent.run_id, runtime_context=wrong, gate=lambda *_: {"ok": True}
        ))
        assert denied["error_code"] == "owner_changed", key
    assert len(state.calls) == 1


def test_cleared_conversation_cannot_turn_repeated_request_into_new_run(setup_gateway):
    from app.domain.shared_services.conversation_service import lock_conversation_session
    from tests.fixtures.conversation_scope import host_session

    state = setup_gateway
    with state.actor.factory.begin() as db:
        lock_conversation_session(
            db, session_id="chat-one", user_id=state.actor.user_id, create=True
        )
    state.context.update(
        conversation_id="chat-one", session_id="chat-one", _conversation_revision=0
    )
    first = asyncio.run(state.invoke())
    with state.actor.factory.begin() as db:
        host_session(db, state.actor, "chat-one").revision = 1
    state.context["_conversation_revision"] = 1
    rejected = asyncio.run(state.invoke())
    assert rejected["run_id"] == first["run_id"] and rejected["error_code"] == "owner_changed"
    assert len(state.calls) == 1


def test_owner_or_authentication_cannot_be_borrowed_from_input(setup_gateway, trusted_actor):
    state = setup_gateway
    first = asyncio.run(state.invoke())
    other = trusted_actor()
    result = asyncio.run(
        state.invoke(
            run_id=first["run_id"], runtime_context={**other.context, "turn_id": "new-request"}
        )
    )
    assert result["error_code"] == "owner_changed"
    result = asyncio.run(
        state.invoke(runtime_context={"turn_id": "untrusted"}, input_data=state.context)
    )
    assert result["ok"] is False and len(state.calls) == 1


def test_missing_deployment_config_preserves_original_run_pointer_without_replanning(setup_gateway):
    state = setup_gateway
    first = asyncio.run(state.invoke())
    result = _resume_turn(state, first["run_id"], "answer-two", settings=RuntimeSettings())
    assert result["run_id"] == first["run_id"] and result["exit_status"] == "runtime_policy_blocked"
    assert result["legacy_fallback_allowed"] is False and len(state.calls) == 1
    assert state.repository.get(first["run_id"]).status == "waiting_user"


def test_startup_failure_has_durable_blocked_parent_and_no_replay(
    setup_gateway, monkeypatch, caplog
):
    state = setup_gateway

    def fail(_app):
        raise ConnectionError("private server failed with a secret")

    monkeypatch.setattr(gateway, "LocalRuntimeServer", fail)
    result = asyncio.run(state.invoke())
    assert result["error_code"] == "runtime_unavailable" and "secret" not in json.dumps(result)
    assert result["failure_stage"] == "runtime_startup"
    assert result["execution_started"] is False
    assert "stage=runtime_startup" in caplog.text and "ConnectionError" in caplog.text
    assert "secret" not in caplog.text
    from app.application.agent_runtime.chat import runtime_chat_payload

    payload = runtime_chat_payload(result)
    assert payload["execution_started"] is False
    assert "启动" in payload["response"] and "本轮未开始执行" in payload["response"]
    assert state.repository.get(result["run_id"]).status == "blocked"
    duplicate = asyncio.run(state.invoke())
    assert duplicate["deduplicated"] is True and state.calls == []


def test_startup_programming_error_propagates_unchanged(setup_gateway, monkeypatch):
    state = setup_gateway
    error = RuntimeError("synthetic startup programming failure")

    def fail(_app):
        raise error

    monkeypatch.setattr(gateway, "LocalRuntimeServer", fail)
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(state.invoke())
    assert raised.value is error
    assert state.calls == []


@pytest.mark.parametrize("thread_alive", [False, True])
def test_unready_local_server_persists_blocked_parent_without_replay(
    setup_gateway, monkeypatch, thread_alive
):
    import uvicorn

    from app.infrastructure.xiaox import local_server

    state = setup_gateway
    thread = Mock()
    thread.is_alive.return_value = thread_alive
    server = SimpleNamespace(started=False, should_exit=False, run=Mock())
    monkeypatch.setattr(uvicorn, "Server", lambda _config: server)
    monkeypatch.setattr(local_server, "threading", SimpleNamespace(Thread=lambda **_: thread))
    monkeypatch.setattr(
        local_server, "time", SimpleNamespace(monotonic=Mock(side_effect=[0.0, 11.0]))
    )
    endpoints = []

    def start(app):
        endpoint = local_server.LocalRuntimeServer(app)
        endpoints.append(endpoint)
        return endpoint

    monkeypatch.setattr(gateway, "LocalRuntimeServer", start)
    result = asyncio.run(state.invoke())
    assert result["error_code"] == "runtime_unavailable"
    assert state.repository.get(result["run_id"]).status == "blocked"
    assert server.should_exit is True
    assert endpoints[0]._socket.fileno() == -1
    thread.join.assert_called_once_with(5)
    duplicate = asyncio.run(state.invoke())
    assert duplicate["deduplicated"] is True and len(endpoints) == 1
    assert state.calls == []


def test_private_endpoint_startup_failure_is_operational_and_closes_resources(monkeypatch):
    import uvicorn

    from app.infrastructure.xiaox import local_server

    sock = Mock()
    sock.getsockname.return_value = ("127.0.0.1", 19113)
    thread = Mock()
    thread.is_alive.return_value = False
    server = Mock(started=False)
    monkeypatch.setattr(local_server.socket, "socket", Mock(return_value=sock))
    monkeypatch.setattr(local_server.threading, "Thread", Mock(return_value=thread))
    monkeypatch.setattr(uvicorn, "Config", Mock())
    monkeypatch.setattr(uvicorn, "Server", Mock(return_value=server))

    with pytest.raises(ConnectionError, match="Private runtime endpoint failed to start"):
        with local_server.LocalRuntimeServer(object()):
            pytest.fail("an unavailable endpoint cannot start the runtime")
    assert server.should_exit is True
    thread.join.assert_called_once_with(5)
    sock.close.assert_called_once_with()


def test_sync_entry_preserves_request_inside_running_event_loop(setup_gateway):
    state = setup_gateway

    async def scenario():
        return gateway.run_runtime_task(
            task="解释库存",
            system_prompt="可信说明",
            runtime_context=state.context,
            settings=state.settings,
            completion_mode="reply",
        )

    result = asyncio.run(scenario())
    assert result["run_id"] and len(state.calls) == 1


def test_legacy_request_identity_blocks_replay_before_qualification(setup_gateway, monkeypatch):
    state = setup_gateway
    staged = asyncio.run(state.invoke(**_PAUSED_OPTIONS))
    assert staged["run_id"].startswith("run_codex_")
    previous = state.repository.get(staged["run_id"])
    old = copy.deepcopy(previous)
    old.intent = "codex.runtime"
    old.metadata["runtime_type"] = "codex"
    old.metadata["codex_runtime"] = old.metadata.pop("xiaox_runtime")
    old.final_output["codex_result"] = old.final_output.pop("xiaox_result")
    assert state.repository.save_if_unchanged(old, previous)
    snapshot = state.repository.get(old.run_id).to_dict()
    assert "xiaox_runtime" not in snapshot["metadata"]
    assert "xiaox_result" not in snapshot["final_output"]
    assert snapshot["metadata"]["codex_runtime"] == previous.metadata["xiaox_runtime"]
    assert snapshot["final_output"]["codex_result"] == previous.final_output["xiaox_result"]
    unavailable = _forbid_configuration(monkeypatch, "legacy replay must not qualify")
    result = asyncio.run(state.invoke(settings=None, **_PAUSED_OPTIONS))
    assert result["run_id"] == old.run_id
    assert result["error_code"] == "runtime_migration_required"
    assert result["retryable"] is False
    assert state.repository.get(old.run_id).to_dict() == snapshot
    assert state.repository.get(old.run_id.replace("run_codex_", "run_xiaox_", 1)) is None
    unavailable.assert_not_called()
    assert state.calls == [] and state.servers == []


def test_dual_request_namespaces_are_not_merged_or_executed(setup_gateway, monkeypatch):
    state = setup_gateway
    staged = asyncio.run(state.invoke(**_PAUSED_OPTIONS))
    old_id = staged["run_id"]
    renamed_id = old_id.replace("run_codex_", "run_xiaox_", 1)
    assert renamed_id != old_id
    original = state.repository.get(old_id)
    other = AgentRun(
        run_id=renamed_id, user_id=original.user_id, intent="xiaox.runtime", message="历史记录"
    )
    state.repository.save(other)
    snapshots = {rid: state.repository.get(rid).to_dict() for rid in (old_id, renamed_id)}
    unavailable = _forbid_configuration(monkeypatch, "split request must not qualify")
    for run_id in (None, old_id):
        result = asyncio.run(
            state.invoke(
                settings=None, run_id=run_id, **{**_PAUSED_OPTIONS, "start_paused": run_id is None}
            )
        )
        assert result["error_code"] == "runtime_identity_conflict"
        assert result["retryable"] is False
    assert all(state.repository.get(rid).to_dict() == saved for rid, saved in snapshots.items())
    unavailable.assert_not_called()
    assert state.calls == [] and state.servers == []


def test_interactive_workspace_bound_at_admission_and_resume(setup_gateway, trusted_actor):
    state = setup_gateway
    admin = trusted_actor(tenant_id=None, tier="admin", role="admin")
    context = dict(admin.context, turn_id="workspace")
    first = asyncio.run(state.invoke(
        _interactive_chat=True, runtime_context=context, completion_mode="auto"
    ))
    assert first["exit_status"] == "waiting_user", first
    if gateway.sys.platform not in {"darwin", "linux"}:
        assert not state.calls[-1]["config"].native_workspace
        return
    assert state.calls[-1]["config"].native_workspace
    assert state.calls[-1]["runtime_config"]["native_workspace"] is True
    resumed = asyncio.run(state.invoke(
        run_id=first["run_id"], runtime_context=dict(context, turn_id="again"), completion_mode="auto"
    ))
    assert resumed["exit_status"] == "waiting_user", resumed
    assert state.calls[-1]["config"].native_workspace
    assert not gateway._workspace_authorized(context, previous=False)
    with pytest.raises(gateway.XiaoxBindingError, match="原任务的本地执行权限已变化"):
        gateway._workspace_authorized(context, eligible=False, previous=True)
    for key in ("_credential_authorization", "_mod_authorization", "_employee_gate_contract"):
        assert not gateway._workspace_authorized({**context, key: None})
    for key in ("employee_id", "parent_run_id", "mod_id", "active_mod_id"):
        assert not gateway._workspace_authorized({**context, key: "other"})
    for ctx in (dict(context, turn_id="plan", _runtime_execution_mode="plan"),
                dict(state.context, native_workspace=True, runtime_native_workspace=True)):
        result = asyncio.run(state.invoke(
            _interactive_chat=True, runtime_context=ctx, completion_mode="auto"
        ))
        assert result["exit_status"] == "waiting_user", result
        assert not state.calls[-1]["config"].native_workspace


def test_interactive_read_only_goal_does_not_authorize_a_sample_export(setup_gateway, trusted_actor):
    actor = trusted_actor(tenant_id=None, tier="admin", role="admin")
    context = dict(actor.context, turn_id="staff", _runtime_execution_mode="execute")
    result = asyncio.run(setup_gateway.invoke(
        task="独立核对题：请现在只读核查本公司实际可用的 AI 员工，找两个岗位接力，先读取 CSV，再生成 Excel。不派工。",
        runtime_context=context, _interactive_chat=True, completion_mode="auto",
    ))
    meta = setup_gateway.repository.get(result["run_id"]).metadata
    assert meta["runtime_execution_mode"] == meta["runtime_context"]["_runtime_execution_mode"] == "plan"
    assert not meta.get("runtime_native_workspace") and not setup_gateway.calls[-1]["config"].native_workspace
    assert context["_runtime_execution_mode"] == "execute"
