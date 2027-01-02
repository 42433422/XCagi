"""Publish authored Word drafts and revisions through the original action, SQL and HTTP."""

from __future__ import annotations

import hashlib
import time
from io import BytesIO
from types import SimpleNamespace

import pytest
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import (
    SQLAlchemyAgentRunRepository,
)
from app.application.task_conversation_store import TaskConversationStore
from app.domain.office_draft import DRAFT, OFFICE_ACTION
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
)
from app.domain.task_lifecycle.replanning import pin_planning_instructions
from app.fastapi_routes.domains.agent.artifact_routes import router
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.queued_runtime import (
    admit_runtime_request,
    stage_queued_request,
)
from app.infrastructure.xiaox.receipts import intermediate_artifacts, published_drafts
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import original_goal_runtime_config
from tests.fixtures.xiaox_http_runtime import inventory_route, settle_original_goal
from tests.fixtures.xiaox_workbook_runtime import approved_native_actions


@pytest.fixture
def private_office(trusted_actor, monkeypatch, tmp_path):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "workspace"))
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv(
        "XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite")
    )
    actor = trusted_actor(permissions=["tool.generate_office_document.execute"])
    brief = "为组内复盘撰写议程草稿，按反馈修订，最后交付正式文档"
    session, turn = "office-draft-conversation", "first-agenda"
    with tenant_scope(actor.tenant_id):
        TaskConversationStore().save_message(
            session_id=session, user_id=actor.user_id, role="user", content=brief
        )
    parent = AgentRun(str(actor.user_id), brief, status="running")
    parent.metadata.update(
        runtime_type="xiaox",
        runtime_context={
            **actor.context,
            "execution_autonomy_level": 3,
            "local_user_id": actor.user_id,
            "session_id": session,
            "conversation_id": session,
            "turn_id": turn,
            "_conversation_revision": 0,
        },
    )
    contract = build_goal_contract(parent)
    parent.metadata.update(
        runtime_goal_contract=contract, runtime_goal_digest=contract["digest"]
    )
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    repository.save(parent)
    store = XiaoxBindingStore(repository)
    runtime = original_goal_runtime_config(tmp_path / "runtime")
    runtime.runtime_config.update(inventory_route().runtime_identity())
    grant = store.create(parent.run_id, runtime_config=runtime.runtime_config)
    key = canonical_digest({"turn_id": turn, "owner": parent.user_id})

    def register(run, metadata):
        pin_planning_instructions(
            run,
            "Review this original task using its current host receipts.",
            source_sha=None,
            strategy_sha256=None,
        )
        admit_runtime_request(run, key, "original", turn)
        stage_queued_request(run, key, {})
        run.status = "running"
        run.metadata["_xiaox_system_prompt"] = "继续原任务"
        metadata["deadline_at"] = time.time() + runtime.config.turn_timeout_seconds

    store.update(parent.run_id, register)
    settle_original_goal(store, grant, [{"source": brief, "kind": "write"}])
    _, queue, invoke, approve = approved_native_actions(repository, store, actor, grant)
    set_agent_run_repository_for_tests(repository)
    try:
        yield SimpleNamespace(
            actor=actor,
            goal_runtime=runtime,
            parent=parent,
            repository=repository,
            store=store,
            queue=queue,
            invoke=invoke,
            approve=approve,
            key=key,
            turn=turn,
            session=session,
        )
    finally:
        set_agent_run_repository_for_tests(None)


@pytest.fixture
def protected_drafts(monkeypatch):
    """Exercise the original signed path under an explicit tenant boundary."""
    from app.domain.autonomy.autonomy_guard import get_autonomy_guard

    guard = get_autonomy_guard()
    boundaries = {**guard.boundaries_snapshot(), ".".join(OFFICE_ACTION): "confirm"}
    monkeypatch.setattr(guard, "boundaries_snapshot", lambda: boundaries)


@pytest.fixture
def office(private_office, protected_drafts):
    return private_office


def proposal(paragraphs, previous=None):
    return {
        "user_request": "撰写复盘议程",
        "output_format": "docx",
        DRAFT: {
            "title": "每周复盘会议议程",
            "paragraphs": paragraphs,
            "previous_version": previous,
        },
    }


def publish(state, call_id, params, *, inspect_pending=None):
    receipt = state.invoke(call_id, params, *OFFICE_ACTION)
    assert receipt.get("pending_approval"), receipt
    child = state.repository.get(receipt["run_id"])
    import json

    from app.fastapi_routes.domains.agent.route_support import public_run_dict

    prompt = public_run_dict(
        child, read_run=state.repository.get, principal=state.actor.principal
    )["steps"][0]["description"]
    assert all(text in prompt for text in params[DRAFT]["paragraphs"])
    assert params[DRAFT]["paragraphs"][0] not in json.dumps(
        public_run_dict(child, read_run=state.repository.get), ensure_ascii=False
    )

    if params[DRAFT]["previous_version"]:
        assert params[DRAFT]["previous_version"]["sha256"] in prompt
    if inspect_pending is not None:
        inspect_pending(child)
    child = state.approve(receipt)
    rows = state.store.receipt_snapshot(state.parent.run_id)
    verified = next(
        row["receipt"] for row in rows if row["child_run_id"] == child.run_id
    )
    assert verified.get("verified"), (
        child.status,
        child.error,
        child.steps[0].error,
        child.steps[0].output,
        verified,
    )
    return child


def test_approved_authored_draft_is_downloadable_without_accepting_the_goal(
    office, trusted_actor
):
    state = office
    paragraphs = [
        "开场五分钟由主持人展示三项本周偏差。",
        "每位负责人带来一项证据，并在会后确认行动负责人与截止时间。",
    ]
    params = proposal(paragraphs)
    from app.fastapi_routes.domains.agent.agent_routes import router as run_router

    app = FastAPI()
    app.include_router(run_router)
    alternate = trusted_actor(
        user_id=state.actor.user_id,
        tenant_id=state.actor.tenant_id,
        permissions=["tool.generate_office_document.execute"],
    )

    def inspect_pending(child):
        url = f"/api/agent/runs/{child.run_id}"
        with TestClient(app, headers=state.actor.headers) as client:
            authorized = client.get(url)
            assert authorized.status_code == 200, authorized.text
            assert all(
                paragraph in authorized.json()["data"]["steps"][0]["description"]
                for paragraph in paragraphs
            )
            assert authorized.json()["approval"]["step_id"] == child.steps[0].step_id
            alternate_view = client.get(url, headers=alternate.headers)
            assert alternate_view.status_code == 200
            assert not alternate_view.json().get("approval")
            from app.application.agent_orchestrator.task_models import task_id_of_run

            task_url = f"/api/agent/tasks/{task_id_of_run(child)}"
            task_card = client.get(task_url)
            assert task_card.status_code == 200, task_card.text
            assert all(
                paragraph
                in task_card.json()["data"]["active_run"]["steps"][0]["description"]
                for paragraph in paragraphs
            )
            task_hidden = client.get(task_url, headers=alternate.headers)
            assert task_hidden.status_code == 200
            assert all(paragraph not in task_hidden.text for paragraph in paragraphs)
            assert all(paragraph not in alternate_view.text for paragraph in paragraphs)
            from app.db.models.permission import Permission, Role

            with state.actor.factory.begin() as db:
                role = db.query(Role).filter_by(name="user").one()
                original_grant = (
                    db.query(Permission)
                    .filter_by(code="tool.generate_office_document.execute")
                    .one()
                )
                role.permissions.remove(original_grant)
            revoked = client.get(url)
            assert revoked.status_code == 200
            assert "approval" not in revoked.json()
            assert all(paragraph not in revoked.text for paragraph in paragraphs)
            with state.actor.factory.begin() as db:
                role = db.query(Role).filter_by(name="user").one()
                role.permissions.append(
                    db.query(Permission)
                    .filter_by(code="tool.generate_office_document.execute")
                    .one()
                )

    child = publish(state, "agenda-draft", params, inspect_pending=inspect_pending)
    with TestClient(app, headers=alternate.headers) as client:
        archived = client.get(f"/api/agent/runs/{child.run_id}")
        assert archived.status_code == 200
        assert all(paragraph not in archived.text for paragraph in paragraphs)
    parent = state.repository.get(state.parent.run_id)
    [row] = published_drafts(parent, state.repository.get)
    assert (row["version"], row["publication_status"], row["previous_version"]) == (
        1,
        "draft",
        None,
    )
    assert parent.status != "completed"
    assert (
        not parent.artifacts
        and intermediate_artifacts(parent, state.repository.get) == []
    )
    [event] = [
        event for event in parent.events if event.event_type == "artifact.attached"
    ]
    assert {
        k: event.data[k] for k in ("artifact_id", "child_run_id", "publication_status")
    } == {
        "artifact_id": row["artifact_id"],
        "child_run_id": child.run_id,
        "publication_status": "draft",
    }
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=state.actor.headers) as client:
        response = client.get(row["uri"])
    assert response.status_code == 200, response.text
    assert hashlib.sha256(response.content).hexdigest() == row["metadata"]["sha256"]
    assert [p.text for p in Document(BytesIO(response.content)).paragraphs] == [
        params[DRAFT]["title"],
        *paragraphs,
    ]
    assert (
        state.invoke("retry-agenda", params, *OFFICE_ACTION)["run_id"] == child.run_id
    )
    assert len(state.repository.get(child.run_id).tool_calls) == 1
    assert (
        len(
            [
                e
                for e in state.repository.get(parent.run_id).events
                if e.event_type == "artifact.attached"
            ]
        )
        == 1
    )


def activate_worker(state):
    from app.infrastructure.xiaox.lifecycle import begin_runtime_attempt
    from app.infrastructure.xiaox.queued_runtime import (
        _ClaimedRuntimeRepository,
        bind_worker_feedback_window,
    )

    parent = state.repository.get(state.parent.run_id)
    state.queue.enqueue(parent, requested_by=parent.user_id)
    lease = state.queue.claim("draft-worker", lease_seconds=300, run_id=parent.run_id)
    assert lease and lease.run_id == parent.run_id
    repo = _ClaimedRuntimeRepository(state.repository, lease, lease.lease_owner)

    def start(run, ledger):
        worker_turn = run.metadata["_xiaox_queued_request"]["worker_turn_id"]
        admit_runtime_request(
            run,
            canonical_digest({"turn_id": worker_turn, "owner": run.user_id}),
            "worker",
            worker_turn,
        )
        run.status = "running"
        ledger.update(coordinator_active=True, runtime_status="running")
        begin_runtime_attempt(
            run, ledger, generation=ledger["generation"], host_attempt=1
        )
        bind_worker_feedback_window(repo, ledger, ledger["generation"], 1)

    state.store.record_thread(
        parent.run_id,
        "thread-one",
        generation=parent.metadata["xiaox_runtime"]["generation"],
    )
    state.store.update(parent.run_id, start)
    return repo


@pytest.mark.parametrize("finish", [False, True], ids=["revocation", "final-delivery"])
def test_revision_needs_existing_file_and_original_turn_feedback(
    office, trusted_actor, monkeypatch, tmp_path, finish
):
    from app.application.agent_orchestrator.artifact_files import artifact_path
    from app.db.models.user import Session
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.infrastructure.xiaox.lifecycle import begin_runtime_attempt
    from app.infrastructure.xiaox.queued_runtime import bind_worker_feedback_window

    state = office
    v1 = publish(
        state,
        "initial",
        proposal(["组织者先汇报进度差异，再记录三条可验证的改进措施。"]),
    )
    parent_id = state.parent.run_id
    [first] = published_drafts(state.repository.get(parent_id), state.repository.get)
    previous = {
        "run_id": v1.run_id,
        "artifact_id": first["artifact_id"],
        "sha256": first["metadata"]["sha256"],
    }
    revised = proposal(
        ["各组先用十二分钟讨论上周偏差，然后逐条记录改进期限和负责人。"], previous
    )
    with pytest.raises(XiaoxBindingError, match="修订须引用"):
        state.invoke("before-feedback", revised, *OFFICE_ACTION)
    claimed = activate_worker(state)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=state.actor.headers) as client:

        def feedback(version, turn=state.turn):
            return client.post(
                f"/api/agent/runs/{parent_id}/resume",
                json={
                    "request_id": "review-v1",
                    "message": "请增加各组讨论时间。",
                    "runtime_context": {
                        "queued_feedback_for_turn": turn,
                        "artifact_version": version,
                    },
                },
            )

        assert feedback(previous, "other-turn").status_code == 409
        assert feedback({**previous, "sha256": "0" * 64}).status_code == 409
        received = feedback(previous)
        assert received.status_code == 202, received.text
        assert (
            feedback(previous).json()["feedback_receipt"]
            == received.json()["feedback_receipt"]
        )
        with pytest.raises(XiaoxBindingError, match="已收到补充"):
            state.invoke("premature", revised, *OFFICE_ACTION)
        from tests.fixtures.xiaox_runtime import event

        terminal = event(
            "turn/completed",
            {"turn": {"id": "turn-initial", "status": "completed"}},
            turn_id="turn-initial",
        )
        assert state.store.record_runtime_event(
            parent_id,
            terminal,
            generation=state.store.get(parent_id).metadata["generation"],
            host_attempt=1,
        )

        def next_native_attempt(run, ledger):
            begin_runtime_attempt(
                run, ledger, generation=ledger["generation"], host_attempt=2
            )
            bind_worker_feedback_window(claimed, ledger, ledger["generation"], 2)

        state.store.update(parent_id, next_native_attempt)
        with pytest.raises(XiaoxBindingError, match="已经修改"):
            state.invoke(
                "same-body",
                proposal(
                    ["组织者先汇报进度差异，再记录三条可验证的改进措施。"], previous
                ),
                *OFFICE_ACTION,
            )
        v2 = publish(state, "revised", revised)
        restored = SQLAlchemyAgentRunRepository(
            session_factory=state.actor.factory, auto_create=False
        )
        parent = restored.get(parent_id)
        files = sorted(
            published_drafts(parent, restored.get), key=lambda f: f["version"]
        )
        assert (
            len(files) == 2
            and files[1]["previous_version"] == previous
            and files[1]["version"] == 2
        )
        assert files[0]["name"] == files[1]["name"] == "每周复盘会议议程.docx"
        assert len(v1.tool_calls) == len(v2.tool_calls) == 1
        response = client.get(files[1]["uri"])
        assert response.status_code == 200
        assert (
            Document(BytesIO(response.content)).paragraphs[-1].text
            == revised[DRAFT]["paragraphs"][-1]
        )
        assert (
            hashlib.sha256(response.content).hexdigest()
            == files[1]["metadata"]["sha256"]
            != previous["sha256"]
        )
        if finish:
            from app.domain.shared_services.kitten_ai_document.generate import (
                build_docx_bytes,
            )
            from tests.fixtures.xiaox_goal_review import complete_original_goal
            from tests.fixtures.xiaox_http_runtime import fixture_goal_review

            text = "正式议程：各组先讨论十二分钟，再由记录人确认每项工作的负责人和截止日期。"
            final_doc, _ = build_docx_bytes(
                {"title": "周会正式议程", "sections": [{"paragraphs": [text]}]}
            )
            monkeypatch.setattr(
                "app.application.tools.workflow_tools.adapters.generate_document",
                lambda *args: (final_doc, "正式议程.docx"),
            )
            final_child = state.approve(
                state.invoke(
                    "deliver-final",
                    {"user_request": "交付已修订的会议议程", "output_format": "docx"},
                    *OFFICE_ACTION,
                )
            )
            state.store.receipt_snapshot(parent_id)
            second_terminal = event(
                "turn/completed",
                {"turn": {"id": "turn-two", "status": "completed"}},
                turn_id="turn-two",
            )
            assert state.store.record_runtime_event(
                parent_id,
                second_terminal,
                generation=state.store.get(parent_id).metadata["generation"],
                host_attempt=2,
            )

            def independent_review(prompt):
                report = fixture_goal_review(
                    prompt, kind="write", evidence_ids=[final_child.run_id]
                )
                report["feedback_disposition"] = "none"
                return report

            final = complete_original_goal(
                state, monkeypatch, output=text, reviewer=independent_review
            )
            assert final.parent.status == "completed", final.result.get("goal_coverage")
            assert (
                final.result["business_completed"]
                and final.result["goal_coverage"]["completed"]
            )
            assert (
                final.result["goal_coverage"]["verified"]
                == final.result["goal_coverage"]["required"]
                == 2
            )
            assert (
                len(published_drafts(final.parent, restored.get, source_key=state.key))
                == 2
            )
            assert [
                item["run_id"]
                for item in intermediate_artifacts(final.parent, restored.get)
            ] == [final_child.run_id]
            return
        another_login = trusted_actor(
            user_id=state.actor.user_id,
            tenant_id=state.actor.tenant_id,
            permissions=["tool.generate_office_document.execute"],
        )
        assert (
            client.get(files[1]["uri"], headers=another_login.headers).status_code
            == 403
        )
        other = trusted_actor(tenant_id=state.actor.tenant_id + 1)
        assert client.get(files[1]["uri"], headers=other.headers).status_code in {
            403,
            404,
        }
        with pytest.raises(XiaoxBindingError, match="已有修订"):
            state.invoke("fork", proposal(["其他修订内容。"], previous), *OFFICE_ACTION)
        with monkeypatch.context() as moved:
            moved.setenv("WORKSPACE_ROOT", str(tmp_path / "different-root"))
            assert published_drafts(parent, restored.get) == []
            assert client.get(first["uri"]).status_code == 403
        artifact_path(v1.run_id, first["artifact_id"]).write_bytes(b"changed")
        assert client.get(first["uri"]).status_code in {403, 404}
        assert [f["version"] for f in published_drafts(parent, restored.get)] == [2]
        with state.actor.factory.begin() as db:
            db.delete(db.get(Session, state.actor.session_row_id))
        assert not published_drafts(parent, restored.get)
        assert client.get(files[1]["uri"]).status_code in {401, 403}


def test_original_conversation_projection_and_separate_final_evidence(
    office, monkeypatch
):
    import json

    from app.application.agent_orchestrator.artifact_files import artifact_path
    from app.application.ai_chat.conversation_history import (
        restore_runtime_history_files,
    )
    from app.application.ai_chat.dialogue_memory import conversation_key
    from app.domain.shared_services.kitten_ai_document.generate import build_docx_bytes
    from app.domain.task_lifecycle.agent_runtime_contract import (
        _verified_evidence,
        goal_evidence_snapshot,
    )
    from app.fastapi_routes.domains.agent.route_support import public_run_dict
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    state = office
    initial = proposal(["各组按交付时间线回顾问题并登记负责人。"])
    initial["user_request"] = "synthetic-office-routing-note"
    first = publish(state, "initial", initial)
    root = state.repository.get(state.parent.run_id)
    context = {
        **root.metadata["runtime_context"],
        "mod_id": root.metadata["runtime_context"].get("mod_id", ""),
    }
    target = {
        "run_id": root.run_id,
        "turn_id": state.turn,
        "conversation_id": state.session,
    }

    def history(turn):
        binding = {**target, "turn_id": turn}
        meta = {
            "business_harness": {
                **binding,
                "recall_bound": True,
                "queued_reply": True,
                "conversation_key": conversation_key(context),
            },
            "summary": {**binding, "action": "runtime_reply", "status": "queued"},
            "ui": {"draftArtifacts": [{"uri": "forged"}]},
        }
        page = {
            "messages": [
                {
                    "role": "assistant",
                    "content": "原任务仍在执行",
                    "metadata": json.dumps(meta),
                }
            ]
        }
        restore_runtime_history_files(page, context)
        return json.loads(page["messages"][0]["metadata"])["ui"]

    public = public_run_dict(root, read_run=state.repository.get)
    assert initial[DRAFT]["paragraphs"][0] not in json.dumps(
        public_run_dict(first, read_run=state.repository.get), ensure_ascii=False
    )
    assert initial["user_request"] not in json.dumps(public, ensure_ascii=False)
    [draft] = public["draft_artifacts"]
    assert history(state.turn)["draftArtifacts"] == [draft]
    assert not history("another-turn").get("draftArtifacts")
    assert not history(state.turn).get("outputArtifacts")

    def evidence():
        rows = state.store.receipt_snapshot(root.run_id)
        return _verified_evidence(
            goal_evidence_snapshot(root.metadata["runtime_goal_contract"], rows, "")
        )

    assert evidence() == {}
    final_content, _ = build_docx_bytes(
        {
            "title": "周会正式议程",
            "sections": [
                {"paragraphs": ["会前提交进度，按序核对已指定的改进负责人。"]}
            ],
        }
    )
    monkeypatch.setattr(
        "app.application.tools.workflow_tools.adapters.generate_document",
        lambda *args: (final_content, "正式议程.docx"),
    )
    final_params = {"user_request": "交付正式的周会议程", "output_format": "docx"}
    completed = state.approve(
        state.invoke("ordinary-final", final_params, *OFFICE_ACTION)
    )
    assert set(evidence()) == {completed.run_id}
    assert [
        f["run_id"]
        for f in intermediate_artifacts(
            state.repository.get(root.run_id), state.repository.get
        )
    ] == [completed.run_id]
    newkey = canonical_digest({"turn_id": "new-turn", "owner": root.user_id})

    def advance(run, _):
        admit_runtime_request(run, newkey, "new-brief", "new-turn")
        stage_queued_request(run, newkey, {})
        run.status = "running"

    state.store.update(root.run_id, advance)
    assert (
        published_drafts(state.repository.get(root.run_id), state.repository.get) == []
    )
    assert history(state.turn)["draftArtifacts"] == [draft]
    with pytest.raises(XiaoxBindingError, match="与本轮不同"):
        state.invoke("old-retry", initial, *OFFICE_ACTION)
    artifact_path(first.run_id, draft["artifact_id"]).write_bytes(b"changed")
    assert not history(state.turn).get("draftArtifacts")


@pytest.mark.parametrize("mode", ["manual", "auto", "full"])
def test_private_draft_needs_no_approval(private_office, mode):
    state = private_office
    state.store.update(state.parent.run_id, lambda run, _: run.metadata["runtime_context"].update(chat_approval_mode=mode))
    receipt = state.invoke(
        "policy", proposal(["讨论每个未交事项的负责人和可交付日期。"]), *OFFICE_ACTION
    )
    child = state.repository.get(receipt["run_id"])
    assert receipt.get("verified") and not receipt.get("pending_approval"), receipt
    assert not any("approv" in e.event_type for e in child.events)
    state.store.receipt_snapshot(state.parent.run_id)
    assert [
        f["run_id"]
        for f in published_drafts(
            state.repository.get(state.parent.run_id), state.repository.get
        )
    ] == [child.run_id]


def test_unsettled_model_keeps_verified_draft_without_replay(office, monkeypatch):
    import json

    from app.application.agent_runtime.public_result import public_runtime_result
    from app.application.ai_chat.conversation_history import restore_runtime_history_files
    from app.application.ai_chat.dialogue_memory import conversation_key
    from app.application.ai_chat.queued_chat_delivery import metered_delivery, queued_chat_payload
    from app.domain.task_lifecycle.agent_runtime_results import classify_runtime_result

    child = office.approve(office.invoke("memo", proposal(["仅供测试"]), *OFFICE_ACTION))
    rows = office.store.receipt_snapshot(office.parent.run_id)
    parent = office.repository.get(office.parent.run_id)
    parent.status = "blocked"
    native = parent.metadata["xiaox_runtime"]
    native["model_reconciliation_required"] = True
    result = {"run_id": parent.run_id, "runtime": "xiaox"}
    classify_runtime_result(result, rows, native, "reply", "failed")
    assert result["execution_state"] == "partial" and result["verified_operations"]
    assert result["retryable"] is False and not result["ok"]
    public = public_runtime_result(result)
    for state in ("partial", "unknown"):
        public["execution_state"] = state
        payload = queued_chat_payload(office.repository, parent, public, office.session)
        [file] = payload["data"]["output_artifacts"]
        assert file["run_id"] == child.run_id and file["uri"] in payload["response"]
        assert not payload["requires_reconciliation"] and payload["model_reconciliation_required"]
        assert not payload["success"] and not payload["retryable"]
    assert not metered_delivery(office.repository, parent, public, "other")
    parent.metadata["runtime_requests"][office.key].update(state="returned", result=public)
    monkeypatch.setattr(office.repository, "get", lambda key, get=office.repository.get:
                        parent if key == parent.run_id else get(key))
    context = {"mod_id": "", **parent.metadata["runtime_context"]}
    binding = {"run_id": parent.run_id, "turn_id": office.turn, "conversation_id": office.session}
    meta = {
        "business_harness": dict(**binding, recall_bound=True, queued_reply=True,
                                 conversation_key=conversation_key(context)),
        "summary": dict(**binding, action="runtime_reply", status="unknown"),
    }
    row = {"role": "assistant", "content": "结果待核对", "metadata": json.dumps(meta)}
    restore_runtime_history_files({"messages": [row]}, context)
    assert file["uri"] in row["content"]
    assert json.loads(row["metadata"])["summary"]["status"] == "partial"
    from app.application.task_conversation_store import _refresh_queued_turn

    turn = _refresh_queued_turn(context, {**binding, "status": "partial"}, row)
    assert turn["reply_completed"] and not turn["business_completed"] and file["uri"] in turn["message"]
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=office.actor.headers) as client:
        response = client.get(file["uri"])
        assert response.status_code == 200
        assert hashlib.sha256(response.content).hexdigest() == file["metadata"]["sha256"]
    native["calls"]["unresolved"] = {"state": "unknown"}
    mixed = {}
    classify_runtime_result(mixed, [*rows, {"state": "unknown"}], native, "reply", "failed")
    assert mixed["execution_state"] == "unknown" and not mixed["verified_operations"]
    assert not metered_delivery(office.repository, parent, public, office.key)


def test_failed_native_turn_keeps_previously_published_files(office, monkeypatch):
    from app.domain.shared_services.kitten_ai_document.generate import build_docx_bytes
    from tests.fixtures.xiaox_goal_review import complete_original_goal
    from tests.fixtures.xiaox_http_runtime import fixture_goal_review
    from tests.fixtures.xiaox_runtime import event

    state = office
    publish(state, "initial", proposal(["讨论本周风险；各负责人须列出风险触发条件。"]))
    annex, _ = build_docx_bytes(
        {
            "title": "风险登记表",
            "sections": [{"paragraphs": ["请在会前登记观察到的风险与责任人。"]}],
        }
    )
    monkeypatch.setattr(
        "app.application.tools.workflow_tools.adapters.generate_document",
        lambda *args: (annex, "风险登记表.docx"),
    )
    child = state.approve(
        state.invoke(
            "annex",
            {"user_request": "先交付会议附件", "output_format": "docx"},
            *OFFICE_ACTION,
        )
    )
    state.store.receipt_snapshot(state.parent.run_id)
    monkeypatch.setattr(
        "tests.fixtures.xiaox_runtime.completed",
        lambda text: [
            event("turn/started", {"turn": {"id": "turn-one", "status": "inProgress"}}),
            event("turn/completed", {"turn": {"id": "turn-one", "status": "failed"}}),
        ],
    )
    failed = complete_original_goal(
        state,
        monkeypatch,
        output="",
        reviewer=lambda prompt: fixture_goal_review(
            prompt, kind="write", status="missing", evidence_ids=[]
        ),
    )
    assert failed.parent.status in {"failed", "blocked"} and not failed.result.get(
        "business_completed"
    )
    [draft] = published_drafts(
        failed.parent, state.repository.get, source_key=state.key
    )
    [file] = intermediate_artifacts(failed.parent, state.repository.get)
    assert file["run_id"] == child.run_id
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=state.actor.headers) as client:
        for item in (draft, file):
            response = client.get(item["uri"])
            assert response.status_code == 200
            assert (
                hashlib.sha256(response.content).hexdigest()
                == item["metadata"]["sha256"]
            )


@pytest.fixture
def cooperation_office(trusted_actor, monkeypatch, tmp_path, request, protected_drafts):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "workspace"))
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
    from app.db.models.user import Session as UserSession
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context
    from app.infrastructure.auth.agent_principal import require_agent_principal
    from tests.test_application.test_admin_duty_dispatch import _set_host

    _set_host(monkeypatch, "enterprise")
    kind = getattr(request, "param", "owner")
    tenant = 8 if kind == "peer" else 7
    admin = kind != "ordinary"
    actor = trusted_actor(
        role="admin" if admin else "user",
        tier="admin" if admin else "enterprise",
        tenant_id=tenant,
        permissions=["tool.generate_office_document.execute", "tool.employee.execute"],
    )
    with actor.factory.begin() as db:
        row = db.get(UserSession, actor.session_row_id)
        row.tenant_id, row.account_kind, row.market_is_admin, row.market_user_id = (
            tenant,
            "admin" if admin else "enterprise",
            admin,
            41 if kind == "owner" else 42,
        )
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    actor.context = request_runtime_context(actor.request)
    actor.principal = require_agent_principal(actor.request, x_user_id=None)
    brief = "核对内部合成渠道合作条款并撰写非绑定合作意向Word草案"
    session, turn = "office-draft-conversation", "first-agenda"
    with tenant_scope(actor.tenant_id):
        TaskConversationStore().save_message(
            session_id=session, user_id=actor.user_id, role="user", content=brief
        )
    parent = AgentRun(str(actor.user_id), brief, status="running", intent="xiaox.runtime")
    parent.metadata.update(
        runtime_type="xiaox",
        runtime_context={
            **actor.context,
            "execution_autonomy_level": 3,
            "local_user_id": actor.user_id,
            "session_id": session,
            "conversation_id": session,
            "turn_id": turn,
            "_conversation_revision": 0,
        },
    )
    contract = build_goal_contract(parent)
    parent.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    repository.save(parent)
    store = XiaoxBindingStore(repository)
    runtime = original_goal_runtime_config(tmp_path / "runtime")
    runtime.runtime_config.update(inventory_route().runtime_identity())
    grant = store.create(parent.run_id, runtime_config=runtime.runtime_config)
    key = canonical_digest({"turn_id": turn, "owner": parent.user_id})

    def register(run, metadata):
        pin_planning_instructions(
            run,
            "Review this original task using its current host receipts.",
            source_sha=None,
            strategy_sha256=None,
        )
        admit_runtime_request(run, key, "original", turn)
        stage_queued_request(run, key, {})
        run.status = "running"
        run.metadata["_xiaox_system_prompt"] = "继续原任务"
        metadata["deadline_at"] = time.time() + runtime.config.turn_timeout_seconds

    store.update(parent.run_id, register)
    settle_original_goal(store, grant, [{"source": brief, "kind": "write"}])
    bridge, queue, invoke, approve = approved_native_actions(repository, store, actor, grant)
    set_agent_run_repository_for_tests(repository)
    try:
        yield SimpleNamespace(
            actor=actor,
            goal_runtime=runtime,
            parent=parent,
            repository=repository,
            store=store,
            queue=queue,
            invoke=invoke,
            approve=approve,
            discover=lambda query: bridge.invoke(
                grant.mcp_token, "capability_search", {"query": query, "employees_only": True}
            ),
            key=key,
            turn=turn,
            session=session,
        )
    finally:
        set_agent_run_repository_for_tests(None)


@pytest.mark.parametrize("model", ["reseller", "asset_acquisition", "equity_investment"])
def test_original_partner_receipt_to_private_versioned_word(
    cooperation_office, trusted_actor, monkeypatch, model
):
    state = cooperation_office
    roster = state.discover("生态合作经理")
    matches = [
        row
        for row in roster["employees"]
        if row["employee_id"] == "ecosystem-partner-onboard-officer"
    ]
    assert len(matches) == 1
    assert matches[0].get("actions_status") == "observed"
    assert (
        "prepare_cooperation_proposal"
        in matches[0]["employee_input_schema"]["properties"]["action"]["enum"]
    )
    exact_id = state.discover("ecosystem-partner-onboard-officer")
    selected = [
        row
        for row in exact_id["employees"]
        if row["employee_id"] == "ecosystem-partner-onboard-officer"
    ]
    assert (
        len(selected) == 1
        and selected[0]["employee_input_schema"] == matches[0]["employee_input_schema"]
    )
    broad = state.discover("")
    assert all("employee_input_schema" not in item for item in broad["employees"])
    assert roster.get("employee_execution_contract")
    terms = {
        "reseller": {
            "gross_revenue": "100.05",
            "delivery_cost": "20",
            "partner_share_percent": "12.50",
            "minimum_company_net": "60",
            "partner_budget": "120",
            "customer_total": "100.05",
        },
        "asset_acquisition": {
            "proposed_price": "500000",
            "asset_scope": "合成资产",
            "exclusive_scope": "待谈",
            "retained_rights": "待谈",
            "ip_ownership_evidence": "待核实",
        },
        "equity_investment": {
            "investment_amount": "800000",
            "equity_percent": "20",
            "investment_structure": "new_equity",
        },
    }[model]
    params = {
        "employee_id": "ecosystem-partner-onboard-officer",
        "task": "核对内部合成合作条款",
        "input": {
            "action": "prepare_cooperation_proposal",
            "partner_profile": {
                "partner_name": "合成伙伴",
                "goal": "内部模拟合作",
                "model": model,
                "terms": terms,
            },
        },
    }
    receipt = state.invoke("partner-scenario", params, "employee", "execute")
    assert receipt.get("pending_approval"), receipt
    child = state.approve(receipt)
    assert child.status == "completed", (
        child.status,
        child.error,
        child.tool_calls[0].metadata.get("verification"),
    )
    original = next(
        row["receipt"]
        for row in state.store.receipt_snapshot(state.parent.run_id)
        if row["child_run_id"] == child.run_id
    )
    assert original.get("verified"), original
    actual = child.tool_calls[0].output["data"]["result"]["outputs"][0]["output"]
    assert actual["model"] == model and actual["read_only"]
    if model == "reseller":
        assert actual["may_make_binding_offer"] is False
    else:
        assert (
            actual["meta"]["binding_offer"] is False and "owner_review_required" in actual["issues"]
        )
    paragraphs = [
        "对方：" + actual["partner_name"],
        actual["external_draft"],
        "未决条件：公司负责人审批。此为非绑定意向，不是签约或付款承诺。",
    ]
    doc_params = {
        "user_request": f"合作意向草案（原员工回执：{child.run_id}）",
        "output_format": "docx",
        DRAFT: {
            "title": "合成渠道合作意向草案",
            "paragraphs": paragraphs,
            "previous_version": None,
        },
    }
    doc = publish(state, "partner-draft", doc_params)
    parent = state.repository.get(state.parent.run_id)
    (row,) = published_drafts(parent, state.repository.get)
    assert row["publication_status"] == "draft" and row["version"] == 1
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=state.actor.headers) as client:
        retrieved = client.get(row["uri"])
    assert retrieved.status_code == 200
    assert hashlib.sha256(retrieved.content).hexdigest() == row["metadata"]["sha256"]
    assert [p.text for p in Document(BytesIO(retrieved.content)).paragraphs] == [
        doc_params[DRAFT]["title"],
        *paragraphs,
    ]
    other = trusted_actor(tenant_id=8, permissions=["tool.generate_office_document.execute"])
    with TestClient(app, headers=other.headers) as client:
        assert client.get(row["uri"]).status_code in (403, 404)
    assert doc.run_id != child.run_id and parent.status != "completed"  # draft != deal
    from app.application.admin_control.cooperation_intent import (
        confirmation_text,
        invitation_text,
        notify_confirmed_intent,
    )
    from app.application.admin_control.solution_reception import PARTNER
    from app.application.im_app_service import ImApplicationService
    from app.db.models.im import ImMessage

    version = {
        "run_id": row["run_id"],
        "artifact_id": row["artifact_id"],
        "sha256": row["metadata"]["sha256"],
    }
    colleague = trusted_actor(tenant_id=7, role="user")
    uninvited = trusted_actor(tenant_id=7, role="user")
    published = []
    monkeypatch.setattr(
        "app.application.employee_runtime.scheduler_failure_notice._publish",
        lambda report: published.append(report),
    )
    with state.actor.factory() as db:
        svc = ImApplicationService(db)
        conv = svc.get_or_create_direct(state.actor.user_id, colleague.user_id)["id"]
        invite = svc.send_message(
            conv,
            state.actor.user_id,
            invitation_text(version, [doc_params[DRAFT]["title"], *paragraphs]),
        )["message"]["id"]
        wrong = svc.send_message(conv, colleague.user_id, "同意，但没确认具体版本")["message"]["id"]
        accepted = svc.send_message(conv, colleague.user_id, confirmation_text(version))["message"][
            "id"
        ]
        own = svc.send_message(conv, state.actor.user_id, confirmation_text(version))["message"][
            "id"
        ]
        uninvited_conv = svc.get_or_create_direct(state.actor.user_id, uninvited.user_id)["id"]
        otherconv = svc.get_or_create_direct(state.actor.user_id, other.user_id)["id"]
        otherinvite = svc.send_message(
            otherconv,
            state.actor.user_id,
            invitation_text(version, [doc_params[DRAFT]["title"], *paragraphs]),
        )["message"]["id"]
        otheranswer = svc.send_message(otherconv, other.user_id, confirmation_text(version))[
            "message"
        ]["id"]

    def notify(i, a, v=version, context=state.actor.context):
        return notify_confirmed_intent(
            state.repository, parent.run_id, v, invitation_id=i, confirmation_id=a, context=context
        )

    # No owner mapping, no notice.
    with pytest.raises(PermissionError):
        notify(invite, accepted)
    with state.actor.factory() as db:
        ImApplicationService(db).ensure_employee_user(PARTNER, owner_user_id=state.actor.user_id)
    for i, a in ((invite, wrong), (invite, own), (otherinvite, otheranswer)):
        with pytest.raises(PermissionError):
            notify(i, a)
    with pytest.raises(PermissionError):
        notify(invite, accepted, {**version, "sha256": "a" * 64})
    with pytest.raises(PermissionError):
        notify(invite, accepted, context=other.context)
    assert published == []
    # Existing authenticated mobile IM inbound now consumes the exact version reply.
    from unittest.mock import AsyncMock

    from app.fastapi_routes import internal_im

    monkeypatch.setattr(internal_im, "HostSessionLocal", state.actor.factory)
    monkeypatch.setattr(internal_im, "get_host_engine", lambda: state.actor.factory.kw["bind"])
    monkeypatch.setattr(internal_im, "_push_mobile_im_message", AsyncMock())
    mobile = FastAPI()
    mobile.include_router(internal_im.router)
    url = f"/api/mobile/v1/im/conversations/{conv}/messages"
    with TestClient(mobile) as client:
        denied = client.post(url, json={"body": confirmation_text(version)})
        assert denied.status_code == 401
        no_version = client.post(url, headers=colleague.headers, json={"body": "同意"})
        assert no_version.status_code == 200 and not no_version.json().get("cooperation_intent")
        wrong_version = client.post(
            url,
            headers=colleague.headers,
            json={"body": confirmation_text({**version, "sha256": "a" * 64})},
        )
        assert (
            wrong_version.status_code == 200
            and wrong_version.json()["cooperation_intent"]["status"]
            == "awaiting_authorized_confirmation"
        )
        not_invited = client.post(
            f"/api/mobile/v1/im/conversations/{uninvited_conv}/messages",
            headers=uninvited.headers,
            json={"body": confirmation_text(version)},
        )
        assert (
            not_invited.status_code == 200
            and not_invited.json()["cooperation_intent"]["status"]
            == "awaiting_authorized_confirmation"
        )
        assert not published
        if model != "asset_acquisition":
            result = client.post(
                url, headers=colleague.headers, json={"body": confirmation_text(version)}
            )
    if model == "asset_acquisition":
        from app.fastapi_routes import im_routes

        monkeypatch.setattr(im_routes, "HostSessionLocal", state.actor.factory)
        monkeypatch.setattr(im_routes, "_ensure_schema", lambda: None)
        # Preserve actual authenticated route and SQL message/notice; no external fanout.
        monkeypatch.setattr(im_routes, "push_im_message_to_members", AsyncMock(return_value=[]))
        monkeypatch.setattr(im_routes, "_notify_offline_im_members", AsyncMock())
        web = FastAPI()
        web.include_router(im_routes.router)
        with TestClient(web) as client:
            result = client.post(
                f"/api/im/conversations/{conv}/messages",
                headers=colleague.headers,
                json={"body": confirmation_text(version)},
            )
    assert (
        result.status_code == 200 and result.json()["cooperation_intent"]["status"] == "notified"
    ), result.text
    accepted_api = result.json()["message"]["id"]
    replay = notify(invite, accepted_api)
    assert (
        replay["status"] == "already_notified"
        and replay["receipt"]["binding_offer"] is False
        and len(published) == 1
    )
    notice_id = replay["receipt"]["notice_message_id"]
    with state.actor.factory() as db:
        msg = db.get(ImMessage, notice_id)
        svc = ImApplicationService(db)
        notices = svc.list_messages(msg.conversation_id, state.actor.user_id)
        assert len(notices) == 1 and notices[0]["id"] == notice_id
        assert notices[0]["origin"] == "ai" and "非绑定意向" in notices[0]["body"]
        assert version["sha256"] in notices[0]["body"]
        if model != "reseller":
            assert "须由您最终决定" in notices[0]["body"]
        with pytest.raises(PermissionError):
            svc.list_messages(msg.conversation_id, other.user_id)
    final = state.repository.get(parent.run_id)
    assert (
        final.status != "completed"
        and sum(event.event_type == "cooperation.intent.confirmed" for event in final.events) == 1
    )
    if model == "reseller":
        # A genuinely revised original Word version supersedes the first exact
        # invite; neither the old exact digest nor a second old reply may notify.
        from copy import deepcopy

        from app.infrastructure.xiaox.lifecycle import begin_runtime_attempt
        from app.infrastructure.xiaox.queued_runtime import bind_worker_feedback_window
        from tests.fixtures.xiaox_runtime import event

        claimed = activate_worker(state)
        with TestClient(app, headers=state.actor.headers) as client:
            received = client.post(
                f"/api/agent/runs/{parent.run_id}/resume",
                json={
                    "request_id": "revise-cooperation-v1",
                    "message": "请另注明待负责人审核。",
                    "runtime_context": {
                        "queued_feedback_for_turn": state.turn,
                        "artifact_version": version,
                    },
                },
            )
            assert received.status_code == 202, received.text
        terminal = event(
            "turn/completed",
            {"turn": {"id": "turn-initial", "status": "completed"}},
            turn_id="turn-initial",
        )
        assert state.store.record_runtime_event(
            parent.run_id,
            terminal,
            generation=state.store.get(parent.run_id).metadata["generation"],
            host_attempt=1,
        )

        def next_attempt(run, ledger):
            begin_runtime_attempt(run, ledger, generation=ledger["generation"], host_attempt=2)
            bind_worker_feedback_window(claimed, ledger, ledger["generation"], 2)

        state.store.update(parent.run_id, next_attempt)
        revised = deepcopy(doc_params)
        revised[DRAFT]["previous_version"] = version
        revised[DRAFT]["paragraphs"].append("修订：待负责人审核。")
        v2 = publish(state, "partner-draft-revised", revised)
        drafts = published_drafts(state.repository.get(parent.run_id), state.repository.get)
        assert sorted(row["version"] for row in drafts) == [1, 2]
        assert v2.run_id != version["run_id"]
        with TestClient(mobile) as client:
            stale = client.post(
                url, headers=colleague.headers, json={"body": confirmation_text(version)}
            )
            assert (
                stale.status_code == 200
                and stale.json()["cooperation_intent"]["status"]
                == "awaiting_authorized_confirmation"
            )
        assert len(published) == 1


@pytest.mark.parametrize("cooperation_office", ["ordinary", "peer"], indirect=True)
def test_targeted_schema_never_exposes_company_role_to_ordinary_or_peer_actor(cooperation_office):
    for query in ("生态合作经理", "ecosystem-partner-onboard-officer", ""):
        result = cooperation_office.discover(query)
        assert all(
            row["employee_id"] != "ecosystem-partner-onboard-officer" for row in result["employees"]
        )
