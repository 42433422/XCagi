"""Synthetic PNG fixtures exercising the original screen scope and marketing receipt.

No real desktop, customer data, model call, or marketing publication is exercised.
"""

from __future__ import annotations

import base64
import copy
import io
import json

import pytest
from PIL import Image, ImageDraw

from app.application.admin_control.duty_dispatch import platform_employee_actor
from app.application.agent_orchestrator import artifact_files
from app.application.agent_orchestrator.artifact_attachment import ArtifactAttachmentMixin
from app.application.agent_orchestrator.artifact_files import read_owned_run_file, store_run_file
from app.application.agent_orchestrator.run_audit_scope import attach_child_result
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.unified_task import run_owned_by
from app.application.aiopen import agent_bridge, service
from app.db.models.user import Session as UserSession
from app.domain.aiopen.principal import ScreenPrincipal
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.fastapi_routes.domains.agent.route_support import request_runtime_context
from app.infrastructure.auth.agent_principal import AgentPrincipal
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_aiopen_agent_bridge import bridge as bridge
from tests.test_application.test_aiopen_agent_bridge import sessions as sessions


def _synthetic_png(name: str) -> bytes:
    assert name in {"input-preview.png", "result-preview.png"}
    image = Image.new("RGB", (900, 260), "white" if name.startswith("input") else "#eeeeee")
    ImageDraw.Draw(image).text((25, 25), f"SYNTHETIC FIXTURE {name}", fill="black")
    content = io.BytesIO()
    image.save(content, format="PNG")
    return content.getvalue()


def _synthetic_marketing() -> dict:
    return {
        "ok": True,
        "read_only": True,
        "side_effects": [],
        "wechat_moments": {
            "kind": "wechat_moments",
            "publication": "not_published",
            "caption": "synthetic test not marketing delivery",
            "image_count": 2,
            "capture_handoff": {
                "requester": "site-content-editor",
                "recipient": "management_main_agent",
            },
        },
    }


@pytest.fixture
def isolated_artifacts(monkeypatch, tmp_path):
    mod = agent_bridge
    # The original test fake clock starts before imports; the actual 32-second
    # screenshot lease fits its 40-second assertion with a slightly shorter
    # fixture-only budget. Production policy is unchanged.
    import app.application.aiopen.definitions as defs

    monkeypatch.setitem(defs._UI_ACTION_TIMEOUTS, "screenshot", 25)
    monkeypatch.setattr(
        artifact_files, "get_app_data_dir", lambda: str(tmp_path / "private-artifacts")
    )
    (tmp_path / "private-artifacts").mkdir()
    return mod


def _screen_reply(bridge, monkeypatch, *, payload):
    async def send_text(raw):
        message = json.loads(raw)
        bridge.own.sent.append(message)
        service.aiopen_cursor_hub.handle_client_message(
            json.dumps({"id": message["id"], "result": payload}),
            session_id=bridge.own.sid,
        )

    monkeypatch.setattr(bridge.own, "send_text", send_text)


def _bound_task(bridge, params):
    from app.application.agent_orchestrator.result_verification import freeze_verification_contract
    from app.application.agent_orchestrator.run_models import ToolCall
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2

    run, step, context = bridge.task("ui_screenshot", params=params, persist_verification=False)
    run.metadata["plan"]["nodes"].pop()
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id="aiopen",
        action="ui_screenshot",
        params=params.copy(),
        metadata={"attempt_count": 1},
    )
    run.tool_calls.append(call)
    call.metadata["idempotency_key"] = context["idempotency_key"]
    freeze_verification_contract(
        run,
        step,
        call,
        ToolActionSpecV2(
            tool_id="aiopen",
            action="ui_screenshot",
            output_schema={
                "type": "object",
                "required": ["success"],
                "properties": {"success": {"type": "boolean"}},
            },
        ),
        context,
    )
    bridge.repository.save(run)
    return run, step, context


@pytest.mark.parametrize("image_name", ["input-preview.png", "result-preview.png"])
def test_synthetic_png_persists_through_original_host(
    isolated_artifacts, bridge, monkeypatch, image_name
):
    content = _synthetic_png(image_name)
    _screen_reply(
        bridge,
        monkeypatch,
        payload={
            "success": True,
            "data_url": "data:image/png;base64," + base64.b64encode(content).decode(),
            "width": 900,
            "height": 260,
        },
    )
    run, step, context = _bound_task(
        bridge, {"session_id": "owned", "selector": "#input-preview", "save_artifact": True}
    )
    result = AgentToolExecutor().execute(step, runtime_context=context)
    assert result["success"], result
    assert "data_url" not in result
    [file] = result["artifacts"]
    assert file["metadata"]["run_id"] == run.run_id
    assert file["metadata"]["owner_user_id"] == "71" and file["metadata"]["tenant_id"] == "7"
    assert artifact_files.read_verified_run_file(run.run_id, file) == content
    assert not bridge.foreign.sent
    from copy import deepcopy

    from app.application.agent_orchestrator.run_models import artifact_from_dict

    artifact = artifact_from_dict(file)
    wrong = deepcopy(run)
    wrong.user_id = "81"
    with pytest.raises(ValueError, match="owner or tenant"):
        artifact_files.read_owned_run_file(wrong, artifact)


def test_missing_png_is_not_a_delivery(isolated_artifacts, bridge, monkeypatch):
    _screen_reply(bridge, monkeypatch, payload={"success": True, "width": 900, "height": 260})
    run, step, context = _bound_task(
        bridge, {"session_id": "owned", "selector": "#input-preview", "save_artifact": True}
    )
    result = AgentToolExecutor().execute(step, runtime_context=context)
    assert (
        not result["success"] and result["error_code"] == "aiopen_screenshot_artifact_unavailable"
    ), result
    assert result.get("artifacts") == []


def test_foreign_screen_never_yields_file(isolated_artifacts, bridge):
    run, step, context = _bound_task(
        bridge, {"session_id": "foreign", "selector": "#input-preview", "save_artifact": True}
    )
    result = AgentToolExecutor().execute(step, runtime_context=context)
    assert not result["success"]
    assert not result.get("artifacts")
    assert not bridge.foreign.sent


def test_unbound_call_refused_before_screen(isolated_artifacts, bridge):
    _, step, context = bridge.task(
        "ui_screenshot",
        params={"session_id": "owned", "selector": "#input-preview", "save_artifact": True},
    )
    result = AgentToolExecutor().execute(step, runtime_context=context)
    assert not result["success"] and not bridge.own.sent


def _consumer():
    from app.application.admin_control.marketing_materials import project_marketing_materials

    return project_marketing_materials


def test_synthetic_receipts_only_form_bound_marketing_picture_pair(
    isolated_artifacts, bridge, monkeypatch
):
    recipient = _consumer()
    synthetic_marketing = _synthetic_marketing()
    receipt = {
        "data": {
            "outputs": [{"handler": "direct_python", "ok": True, "output": synthetic_marketing}]
        }
    }
    parent = None
    children = []
    for name in ("input-preview.png", "result-preview.png"):
        content = _synthetic_png(name)
        _screen_reply(
            bridge,
            monkeypatch,
            payload={
                "success": True,
                "data_url": "data:image/png;base64," + base64.b64encode(content).decode(),
                "width": 900,
                "height": 260,
            },
        )
        run, step, context = _bound_task(
            bridge,
            {
                "session_id": "owned",
                "selector": "#" + name.removesuffix(".png"),
                "save_artifact": True,
            },
        )
        if parent is None:
            parent = AgentRun(
                user_id=run.user_id,
                message="known synthetic marketing material request",
                status="running",
                metadata={
                    "admin_employee_id": "site-content-editor",
                    "runtime_context": copy.deepcopy(run.metadata["runtime_context"]),
                },
            )
            bridge.repository.save(parent)
        run.metadata["runtime_context"]["parent_run_id"] = parent.run_id
        context["parent_run_id"] = parent.run_id
        bridge.repository.save(run)
        result = AgentToolExecutor().execute(step, runtime_context=context)
        assert result["success"], result
        # Isolated fixture models the existing completion handler with the real
        # successful executor result, never a fake model or synthetic file claim.
        step.output = result
        step.status = "completed"
        call = run.tool_calls[0]
        call.output = result
        call.status = "completed"
        ArtifactAttachmentMixin()._attach_artifacts_from_payload(run, result, source="tool")
        run.status = "completed"
        run.final_output = {"node_outputs": {step.node_id: result}, "success": result["success"]}
        bridge.repository.save(run)
        assert attach_child_result(parent, run)
        bridge.repository.save(parent)
        children.append(run)
        projected = recipient(bridge.repository.get(parent.run_id), receipt, bridge.repository.get)
        assert projected["observed_png_count"] == len(children)
        assert projected["status"] == (
            "ready_for_material_review"
            if len(children) == 2
            else "awaiting_exact_material_receipts"
        )
    assert projected["caption"] == synthetic_marketing["wechat_moments"]["caption"]
    for child, ref, name in zip(
        children, projected["images"], ("input-preview.png", "result-preview.png")
    ):
        assert ref["run_id"] == child.run_id
        artifact = next(a for a in child.artifacts if a.artifact_id == ref["artifact_id"])
        assert read_owned_run_file(child, artifact) == _synthetic_png(name)
    assert projected["publication"] == "not_published"
    # Exercise the actual candidate employee receipt projection, not a bespoke
    # replacement API. Retain the original parent lifecycle unchanged.
    from app.application.admin_control import employee_run

    parent.metadata["admin_employee_key"] = "synthetic-material-request"
    parent.final_output["admin_employee_receipt"] = receipt
    original_status = parent.status
    view = employee_run._receipt(parent, replay=True)
    assert view["marketing_materials"] == projected
    assert parent.status == original_status and "marketing_materials" not in parent.final_output

    # Same saved parent, foreign/incorrect child cannot produce a pair.
    wrong = copy.deepcopy(children[1])
    wrong.user_id = "81"
    assert (
        recipient(
            parent,
            receipt,
            lambda rid: wrong if rid == wrong.run_id else bridge.repository.get(rid),
        )["images"]
        == []
    )
    # Simulate historical/malformed SQL records with all copies agreeing on a
    # missing or wrong field. The original frozen host call must still reject
    # them before attempting file readback, not simply compare two bad receipts.
    from unittest.mock import Mock

    from app.application.admin_control import marketing_materials

    original_reader = marketing_materials.read_owned_run_file
    spy = Mock(wraps=original_reader)
    monkeypatch.setattr(marketing_materials, "read_owned_run_file", spy)
    original_child = children[1]
    for field, invalid in (
        ("tenant_id", "999"),
        ("node_id", "unexpected-node"),
        ("params_sha256", "0" * 64),
        ("sha256", "not-hex"),
        ("sha256", "0" * 64),  # Valid shape but wrong content-derived ID.
        ("size_bytes", 0),
        ("size_bytes", 4 * 1024 * 1024 + 1),
    ):
        for missing in (True, False):
            malformed = copy.deepcopy(original_child)
            copies = [
                malformed.artifacts[0].metadata,
                malformed.tool_calls[0].output["artifacts"][0]["metadata"],
                malformed.steps[0].output["artifacts"][0]["metadata"],
            ]
            for metadata in copies:
                if missing:
                    metadata.pop(field, None)
                else:
                    metadata[field] = invalid
            bridge.repository.save(malformed)
            observed = bridge.repository.get(malformed.run_id)
            assert observed is not None
            stored_copies = [
                observed.artifacts[0].metadata,
                observed.tool_calls[0].output["artifacts"][0]["metadata"],
                observed.steps[0].output["artifacts"][0]["metadata"],
            ]
            assert all(
                field not in meta if missing else meta[field] == invalid for meta in stored_copies
            )
            spy.reset_mock()
            result = recipient(parent, receipt, bridge.repository.get)
            assert result["status"] == "awaiting_exact_material_receipts"
            assert result["images"] == [] and result["observed_png_count"] == 1
            assert all(args[0].run_id != malformed.run_id for args, _ in spy.call_args_list)
    bridge.repository.save(original_child)
    # The repository protects the original frozen metadata from replacement.
    # Independently exercise defensive readback of malformed historical rows,
    # without weakening that SQL write guard to manufacture a bad contract.
    for variant in (
        "contract_missing",
        "contract_wrong",
        "step_receipt_wrong",
        "uri_missing",
        "uri_wrong",
        "artifact_id_wrong",
    ):
        malformed = copy.deepcopy(original_child)
        if variant == "contract_missing":
            malformed.tool_calls[0].metadata.pop("verification_contract")
        elif variant == "contract_wrong":
            malformed.tool_calls[0].metadata["verification_contract"]["input_sha256"] = "0" * 64
        elif variant == "step_receipt_wrong":
            malformed.steps[0].output = copy.deepcopy(malformed.steps[0].output)
            malformed.steps[0].output["artifacts"][0]["metadata"]["node_id"] = "unexpected-node"
        else:
            entries = [
                malformed.tool_calls[0].output["artifacts"][0],
                malformed.steps[0].output["artifacts"][0],
            ]
            if variant == "artifact_id_wrong":
                bogus_id = "png_" + "0" * 32
                malformed.artifacts[0].artifact_id = bogus_id
                uri = f"/api/agent/runs/{malformed.run_id}/artifacts/{bogus_id}"
                for entry in entries:
                    entry["artifact_id"] = bogus_id
            else:
                uri = "" if variant == "uri_missing" else "/unexpected-artifact-uri"
            malformed.artifacts[0].uri = uri
            for entry in entries:
                entry["uri"] = uri
        spy.reset_mock()
        result = recipient(
            parent,
            receipt,
            lambda rid: malformed if rid == malformed.run_id else bridge.repository.get(rid),
        )
        assert result["images"] == [] and result["observed_png_count"] == 1, variant
        assert all(args[0].run_id != malformed.run_id for args, _ in spy.call_args_list)
    bridge.repository.save(original_child)
    assert (
        recipient(parent, receipt, bridge.repository.get)["status"] == "ready_for_material_review"
    )

    absent = recipient(parent, receipt, lambda _: None)
    assert absent["images"] == []
    assert (
        recipient(
            parent,
            {
                "data": {
                    "outputs": [{"handler": "agent", "ok": True, "output": synthetic_marketing}]
                }
            },
            bridge.repository.get,
        )
        is None
    )


def consumer():
    from app.application.admin_control.platform_marketing_materials import (
        project_platform_material_request,
    )

    return project_platform_material_request


def test_platform_owner_pending_request_not_screen_authority(trusted_actor, tmp_path, monkeypatch):
    actor = trusted_actor(role="admin", tier="admin", tenant_id=None)
    with actor.factory.begin() as db:
        session = db.get(UserSession, actor.session_row_id)
        session.account_kind, session.market_is_admin = "admin", True
    context = {**request_runtime_context(actor.request), "turn_id": "synthetic-platform-material"}
    assert platform_employee_actor(context) and not context.get("tenant_id")
    assert ScreenPrincipal.from_ids(actor.user_id, context.get("tenant_id")) is None
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository._agent_run_repository", repo
    )
    synthetic_marketing = _synthetic_marketing()
    selected = {
        "employee_id": "site-content-editor",
        "task": "准备每日朋友圈",
        "input": {"action": "prepare_daily_marketing", "content_change": {"date": "2026-12-30"}},
    }
    parent = AgentRun(
        str(actor.user_id),
        selected["task"],
        status="running",
        intent="xiaox.runtime",
        metadata={
            "runtime_type": "xiaox",
            "runtime_context": copy.deepcopy(context),
            "_xiaox_input_data": {"employee_call": selected},
            "management_dispatch_sha256": canonical_digest(selected),
        },
    )
    step = AgentStep(
        "marketing", "employee", "execute", copy.deepcopy(selected), status="completed"
    )
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id="employee",
        action="execute",
        params=copy.deepcopy(selected),
        status="completed",
    )
    call.output = {
        "success": True,
        "employee_id": "site-content-editor",
        "data": {
            "success": True,
            "employee_id": "site-content-editor",
            "result": {
                "task": selected["task"],
                "handlers": ["direct_python"],
                "outputs": [
                    {"handler": "direct_python", "ok": True, "output": synthetic_marketing}
                ],
            },
        },
    }
    step.output = call.output
    child_context = {
        **context,
        "parent_run_id": parent.run_id,
        "source": "xiaox_runtime",
        "task_id": "synthetic-marketing-task",
    }
    child = AgentRun(
        str(actor.user_id),
        selected["task"],
        status="completed",
        steps=[step],
        tool_calls=[call],
        metadata={"runtime_context": child_context},
    )
    parent.metadata["xiaox_runtime"] = {
        "calls": {
            "material-source": {
                "child_task_id": child_context["task_id"],
                "child_run_id": child.run_id,
                "tool_id": "employee",
                "action": "execute",
                "params": selected,
            }
        }
    }
    repo.save(child)
    repo.save(parent)
    view = consumer()(repo.get(parent.run_id), context, repo.get)
    assert view["status"] == "awaiting_authorized_company_demo_scope"
    assert view["caption"] == synthetic_marketing["wechat_moments"]["caption"]
    assert view["materials"] == [] and not view["dispatched"]
    assert view["source_employee_run_id"] == child.run_id
    # Existing native management receipt route uses the same authorized SQL
    # parent and child. Only add the pending internal materials projection.
    from app.application.admin_control import employee_run

    rendered = employee_run._management_receipt(
        parent, "site-content-editor", "synthetic-platform-material", context, replay=True
    )
    assert rendered["marketing_materials"] == view
    assert parent.status == "running" and "marketing_materials" not in parent.final_output
    assert consumer()(parent, {**context, "tenant_id": "7"}, repo.get) is None
    assert consumer()(parent, {**context, "user_id": "999"}, repo.get) is None
    assert consumer()(parent, {**context, "_actor_authorization": None}, repo.get) is None
    wrong = copy.deepcopy(child)
    wrong.user_id = "999"
    assert consumer()(parent, context, lambda _: wrong) is None
    assert run_owned_by(parent, AgentPrincipal(str(actor.user_id), tenant_id="", is_admin=True))
    assert not run_owned_by(parent, AgentPrincipal("999", tenant_id="", is_admin=True))
    assert not run_owned_by(
        parent, AgentPrincipal(str(actor.user_id), tenant_id="7", is_admin=True)
    )
    # Even an actual valid PNG cannot be published under invented tenant scope.
    with pytest.raises(ValueError, match="tenant scope"):
        store_run_file(
            parent.run_id,
            _synthetic_png("input-preview.png"),
            name="demo.png",
            owner_user_id=int(actor.user_id),
            tenant_id=None,
        )
