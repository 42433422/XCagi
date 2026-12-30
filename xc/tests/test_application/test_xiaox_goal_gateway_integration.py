"""XCAGI sampling -> scoped HTTP/MCP -> dynamic actions -> independent corrective review.

Only the upstream model and business data are synthetic. The native loop,
authorization, LangGraph action execution, SQL, original thread and billing run
normally. This is protocol acceptance, not real-provider qualification or a
measurement of the user's original exam.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from fastapi import FastAPI, Request

from app.application.agent_orchestrator import task_dispatcher
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.agent_runtime import gateway
from app.infrastructure.xiaox.local_server import LocalRuntimeServer
from tests.fixtures import xiaox_http_runtime as fixture
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import pre_receipt as pre_receipt


def _tool_outputs(body):
    return [row for row in body["input"] if row.get("type") == "function_call_output"]


def _goal_stream(index, text, body):
    item = fixture.message(index, text, prefix="msg-goal-fixture")
    return fixture.model_stream(index, item, body["model"])


def _execute_claim(repository, queue, execution, worker):
    dispatcher = task_dispatcher.AgentTaskDispatcher(
        execution_repository=queue, run_repository=repository
    )
    dispatcher._execute_claim(execution, worker)


@contextmanager
def _pinned_runtime(upstream, tmp_path, monkeypatch, native=False):
    with LocalRuntimeServer(upstream) as server:
        settings = fixture.cli_settings(
            tmp_path, server.url, native=native, model="goal-integration-fixture-model",
            provider_id="goal-integration-fixture", api_key_env="XIAOX_GOAL_FIXTURE_KEY",
        )
        monkeypatch.setattr(gateway, "runtime_settings", lambda: settings)
        yield settings


def _queued_host(actor, tmp_path, monkeypatch):
    from app.infrastructure.xiaox import queued_runtime

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XIAOX_GOAL_FIXTURE_KEY", "synthetic-upstream-key")
    repository, initial_balance, task_budget = fixture.cli_host(actor, tmp_path, monkeypatch)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    monkeypatch.setattr(
        queued_runtime,
        "get_task_execution_repository",
        lambda: SQLAlchemyTaskExecutionRepository(session_factory=actor.factory),
    )
    monkeypatch.setattr(task_dispatcher, "notify_agent_task_dispatcher", lambda: None)
    return repository, queue, initial_balance, task_budget


@pytest.mark.integration
@pytest.mark.parametrize("native", [True, False], ids=["rust", "configured-cli"])
@pytest.mark.parametrize("queued", [False, True])
def test_real_cli_corrects_missing_goal_in_original_thread_and_settles_parent(
    trusted_actor, tmp_path, monkeypatch, local_tools, queued, native
):
    from app.application.agent_orchestrator.business_write_guard import capture_worker_claim
    from app.application.facades import tools_facade
    from app.db.models import Product
    from app.infrastructure.billing import model_usage as ledger
    from app.infrastructure.tenant_scope import tenant_scope
    from app.infrastructure.xiaox import transport

    monkeypatch.setattr(transport, "_RuntimeClient", lambda *_: pytest.fail("CLI spawned"))
    fixture.seed_pre_receipt_job(monkeypatch)  # Restore an in-flight independent review.
    actor = trusted_actor(permissions=["product.view"])
    with tenant_scope(actor.tenant_id), actor.factory.begin() as db:
        db.add_all(Product(name=name, model_number=name) for name in ("first", "second"))
    repository, queue, initial_balance, task_budget = _queued_host(actor, tmp_path, monkeypatch)
    dispatched = []
    original_dispatch = tools_facade.execute_registered_workflow_tool

    def dispatch(tool, action, params):
        assert bool(capture_worker_claim()) is queued
        dispatched.append((tool, action, params["keyword"]))
        return original_dispatch(tool, action, params)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    task = "先查询 first 产品，再查询 second 产品"
    upstream = FastAPI()
    requests = []
    observed_parents = []

    stream_count = 0
    verify_count = 0

    @upstream.post("/v1/responses")
    async def respond(request: Request):
        nonlocal stream_count, verify_count
        assert request.headers["authorization"] == "Bearer synthetic-upstream-key"
        body = await request.json()
        requests.append(body)
        if body.get("tools") == []:
            prompt = json.loads(body["input"][1]["content"])
            verify_count += 1
            assert prompt["task"] == "verify_runtime_goal"
            assert prompt["original_request"]["text"] == task
            by_keyword = {row["params"]["keyword"]: row for row in prompt["evidence"]}
            assert set(by_keyword) == ({"first"} if verify_count == 1 else {"first", "second"})
            goals = []
            # Delivery-time review must recover both requested actions from the
            # original user text, even when the first round only read one.
            assert prompt["original_obligations"] == []
            for keyword, source in (
                ("first", "先查询 first 产品"),
                ("second", "再查询 second 产品"),
            ):
                assert source in prompt["original_request"]["text"]
                evidence = by_keyword.get(keyword)
                goals.append(
                    {
                        "goal_id": keyword,
                        "source_id": "request",
                        "source": source,
                        "kind": "read",
                        "status": "satisfied" if evidence else "unmet",
                        "evidence_ids": [evidence["evidence_id"]] if evidence else [],
                        "reason": "Synthetic independent judgement over actual SQL action receipts",
                    }
                )
            content = {
                "goals": goals,
                "violations": [],
                "uncovered_sources": [],
                "feedback": "还缺少 second 产品查询"
                if verify_count == 1
                else "两个原始查询均有实际回执",
            }
            from tests.fixtures.xiaox_goal_review import cite_review_sources

            assert body["stream"] is True
            cite_review_sources(content, prompt["source_batch"])
            index = f"review-{verify_count}"
            return _goal_stream(index, json.dumps(content, ensure_ascii=False), body)
        assert body.get("stream") is True
        stream_count += 1
        index = stream_count
        if index == 1:
            parents = repository.list_recent()
            assert len(parents) == 1 and dispatched == []
            parent = parents[0]
            observed_parents.append(parent.run_id)
            assert parent.metadata["runtime_goal_contract"]["request"]["text"] == task
            assert "runtime_frozen_plan" not in parent.metadata
            action, params = "capability_describe", {"tool_id": "products", "action": "query"}
        elif index in {2, 4}:
            if index == 2:
                outputs = _tool_outputs(body)
                assert "schema_digest" in json.dumps(outputs), "The runtime must return the actual ToolSpec"
            else:
                assert "还缺少 second 产品查询" in json.dumps(body["input"], ensure_ascii=False)
                assert dispatched == [("products", "query", "first")]
            keyword = "first" if index == 2 else "second"
            action, params = (
                "execute_action",
                {
                    "call_id": keyword + "-product",
                    "tool_id": "products",
                    "action": "query",
                    "params": {"keyword": keyword},
                    "schema_digest": get_tool_action_spec("products", "query").schema_digest,
                },
            )
        else:
            assert index in {3, 5}, "Unexpected model call or retired planner fallback"
            outputs = _tool_outputs(body)
            assert outputs, "The runtime must return original action receipts to the model"
            expected = [("products", "query", "first")]
            if index == 5:
                expected.append(("products", "query", "second"))
            assert dispatched == expected
            text = "已查询 first。" if index == 3 else "已按顺序查询 first 和 second。"
            return _goal_stream(index, text, body)
        item = fixture.function_call(
            f"goal-fixture-{index}", fixture.tool_target(body["tools"], action), json.dumps(params)
        )
        return fixture.model_stream(index, item, body["model"])

    with _pinned_runtime(upstream, tmp_path, monkeypatch, native) as settings:
        route = settings.route
        result = gateway.run_runtime_task(
            task=task,
            system_prompt="发现已授权能力，观察实际结果后逐步完成原任务，再独立核验。",
            runtime_context={
                **actor.context,
                "turn_id": f"real-host-goal-fixture-{native}-{queued}",
                # Discovery, actions and corrective review share the original
                # budget; none may consume the guaranteed final review.
                "ai_cost_budget_units": task_budget,
            },
            allowed_actions=["products.query"],
            completion_mode="auto",
            start_queued=queued,
            settings=settings,
        )
        if queued:
            assert result["execution_state"] == "queued" and requests == [] and dispatched == []
            run_id = result["run_id"]
            execution = queue.claim("integration-worker", lease_seconds=120)
            assert execution is not None and execution.run_id == run_id
            _execute_claim(repository, queue, execution, "integration-worker")
            result = repository.get(run_id).final_output["xiaox_result"]
            assert queue.get(run_id).state == "succeeded", json.dumps(
                result, ensure_ascii=False, default=str
            )

    assert result["ok"] is True and result["business_completed"] is True, json.dumps(
        result,
        ensure_ascii=False,
        default=str,
    )
    assert result["runtime_completed"] is True and result["exit_status"] == "completed"
    assert observed_parents == [result["run_id"]]
    parent = repository.get(result["run_id"])
    metadata = parent.metadata["xiaox_runtime"]
    assert metadata["thread_id"].startswith("xcagi-")
    assert len([event for event in parent.events if event.event_type == "runtime.goal.bound"]) == 1
    assert set(metadata["calls"]) == {"first-product", "second-product"}
    children = []
    for keyword in ("first", "second"):
        receipt = metadata["calls"][keyword + "-product"]["receipt"]
        assert receipt["verified"] is True
        child = repository.get(receipt["run_id"])
        assert child.status == "completed" and len(child.tool_calls) == 1
        assert child.tool_calls[0].params["keyword"] == keyword
        children.append(child)
    assert len(repository.list_recent()) == 3
    assert dispatched == [("products", "query", "first"), ("products", "query", "second")]
    assert result["rounds"] == 2
    assert [
        event.data["status"]
        for event in parent.events
        if event.event_type == "runtime.goal.verified"
    ] == ["needs_work", "verified"]
    assert stream_count == 5 and verify_count == 2
    assert len(requests) == len(parent.llm_calls) == result["model_request_attempts"] == 7
    assert all(body["model"] == route.model and body["store"] is False for body in requests)
    assert {record.provider_id for record in parent.llm_calls} == {route.provider_id}
    assert {row["state"] for row in metadata["model_requests"].values()} == {"completed"}
    assert parent.metadata["ai_cost_budget_units"] == task_budget
    assert metadata["verification_budget"]["model_calls"] == 1
    assert metadata["verification_budget"]["max_model_calls"] == 2
    assert sum(row["purpose"] == "verification" for row in metadata["model_requests"].values()) == 2
    assert parent.metadata["reserved_cost_units"] == 0
    assert metadata["coordinator_active"] is False and metadata["revoked"] is True
    assert parent.final_output["business_result"]["success"] is True
    total = sum(record.cost_units for record in parent.llm_calls) + sum(
        record.cost_units for child in children for record in child.tool_calls
    )
    assert parent.metadata["ai_cost_units_total"] == total
    assert ledger.get_model_wallet(str(actor.user_id))["balance_units"] == initial_balance - total


@pytest.mark.integration
def test_original_greeting_after_worker_reconnect(
    trusted_actor, tmp_path, monkeypatch, local_tools, pre_receipt
):
    from app.application.agent_runtime.chat import run_runtime_chat

    actor = trusted_actor(permissions=[])
    repository, _, _, task_budget = _queued_host(actor, tmp_path, monkeypatch)
    upstream = FastAPI()
    requests = []
    response = "你好，今天有什么可以帮你？"

    @upstream.post("/v1/responses")
    async def respond(request: Request):
        body = await request.json()
        requests.append(body)
        if body.get("tools") == []:
            prompt = json.loads(body["input"][1]["content"])
            assert prompt["task"] == "verify_runtime_goal"
            assert prompt["original_request"]["text"] == "你好"
            assert response in json.dumps(prompt, ensure_ascii=False)
            review = fixture.fixture_goal_review(prompt, kind="reply")
            return _goal_stream(2, json.dumps(review, ensure_ascii=False), body)
        return _goal_stream(1, response, body)

    with _pinned_runtime(upstream, tmp_path, monkeypatch):
        result = run_runtime_chat(
            message="你好",
            user_id=str(actor.user_id),
            file_context={},
            context={
                **actor.context,
                "local_user_id": actor.user_id,
                "turn_id": "hello-1",
                "ai_cost_budget_units": task_budget,
            },
        )
        assert result["execution_state"] == "queued" and not requests, result
        run_id = result["runtime_context_update"]["agent_runtime_run_id"]
        assert repository.get(run_id).metadata["runtime_completion_mode"] == "reply"
        with actor.factory() as db:
            engine = db.get_bind()
        engine.dispose()
        repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
        monkeypatch.setattr(gateway, "get_agent_run_repository", lambda: repository)
        execution = queue.claim("greeting-worker", lease_seconds=120)
        assert execution is not None and execution.run_id == run_id
        _execute_claim(repository, queue, execution, "greeting-worker")
        parent = repository.get(run_id)
        result = parent.final_output["xiaox_result"]
        assert queue.get(run_id).state == "succeeded", result
        assert parent.status == "completed" and result["ok"]
        assert response in json.dumps(result, ensure_ascii=False)
        assert parent.metadata["xiaox_runtime"]["calls"] == {}
        assert len(requests) == 1 + int(pre_receipt)
        assert requests[0]["tools"]
        if pre_receipt:
            assert requests[1]["tools"] == []
        assert result["reply_completed"] and not result["business_completed"]
        assert queue.get(run_id).execution_count == 1
        assert queue.claim("second-worker", lease_seconds=120) is None


@pytest.mark.integration
@pytest.mark.parametrize("capacity", [2, 1])
def test_native_parallel_reads_keep_original_grants_and_receipts(
    trusted_actor, tmp_path, monkeypatch, local_tools, capacity
):
    import threading

    from app.application.facades import tools_facade
    from app.db.models import Product
    from app.infrastructure.billing import model_usage as ledger
    from app.infrastructure.tenant_scope import tenant_scope

    actor = trusted_actor(permissions=["product.view"])
    with tenant_scope(actor.tenant_id), actor.factory.begin() as db:
        db.add_all(Product(name=name, model_number=name) for name in ("first", "second"))
    repository, _, initial_balance, budget = _queued_host(actor, tmp_path, monkeypatch)
    monkeypatch.setenv("XCAGI_XIAOX_PARALLEL_READ_LIMIT", str(capacity))
    dispatch = tools_facade.execute_registered_workflow_tool
    barrier = threading.Barrier(capacity, timeout=6)
    finished = threading.Event()
    observed = []

    def query(tool, action, params):
        key = params["keyword"]
        assert (tool, action) == ("products", "query")
        observed.append(("start", key))
        barrier.wait()
        if capacity == 2 and key == "first":
            assert finished.wait(6)
        result = dispatch(tool, action, params)
        observed.append(("end", key))
        finished.set()
        return result

    monkeypatch.setattr(tools_facade, "execute_registered_workflow_tool", query)
    upstream = FastAPI()
    reads = []

    @upstream.post("/v1/responses")
    async def respond(request: Request):
        body = await request.json()
        if not body["tools"]:
            prompt = json.loads(body["input"][1]["content"])
            review = fixture.fixture_goal_review(prompt, kind="read")
            return _goal_stream("review", json.dumps(review, ensure_ascii=False), body)
        reads.append(body)
        target = {"tool_id": "products", "action": "query"}
        if len(reads) == 1:
            call = fixture.function_call("catalog", fixture.tool_target(body["tools"], "capability_describe"),
                                         json.dumps(target))
            return fixture.model_stream(1, call, body["model"])
        if len(reads) == 2:
            items = [
                fixture.function_call(key, fixture.tool_target(body["tools"], "execute_action"), json.dumps({
                    **target, "call_id": key, "params": {"keyword": key},
                    "schema_digest": get_tool_action_spec("products", "query").schema_digest,
                })) for key in ("first", "second")
            ]
            return fixture.model_stream(2, items, body["model"])
        assert len(reads) == 3
        return _goal_stream(3, "已查询两个产品。", body)

    with _pinned_runtime(upstream, tmp_path, monkeypatch, native=True) as settings:
        result = gateway.run_runtime_task(
            task="查询两个产品 first 和 second", system_prompt="按授权查询两项，核验实际回执。",
            runtime_context={**actor.context, "turn_id": f"native-reads-{capacity}", "ai_cost_budget_units": budget},
            allowed_actions=["products.query"], completion_mode="auto", settings=settings,
        )
    parent = repository.get(result["run_id"])
    metadata = parent.metadata["xiaox_runtime"]
    assert result.get("business_completed"), (observed, len(reads), result.get("error_code"),
                                               result.get("error"), list(metadata.get("calls", {})))
    assert [row["call_id"] for row in _tool_outputs(reads[-1])][-2:] == ["call-first", "call-second"]
    if capacity == 2:
        assert set(observed[:2]) == {("start", "first"), ("start", "second")}
        assert observed[2:] == [("end", "second"), ("end", "first")]
    else:
        assert observed == [(stage, key) for key in ("first", "second") for stage in ("start", "end")]
    assert set(metadata["calls"]) == {"first", "second"}
    for key, call in metadata["calls"].items():
        assert call["parallel_read"] and call["receipt"]["verified"]
        child = repository.get(call["receipt"]["run_id"])
        assert len(child.tool_calls) == 1 and child.tool_calls[0].params["keyword"] == key
    assert parent.metadata["reserved_cost_units"] == 0
    assert ledger.get_model_wallet(str(actor.user_id))["balance_units"] == initial_balance - parent.metadata["ai_cost_units_total"]
