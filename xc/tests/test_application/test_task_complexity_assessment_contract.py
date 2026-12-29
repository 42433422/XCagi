"""Runtime assessment feedback and direct-action contracts on the original MCP wire."""

from __future__ import annotations

import copy
from types import SimpleNamespace

from app.application.agent_runtime.task_complexity import KEY, complexity_view
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_task_complexity_runtime import setup as setup
from tests.test_application.test_task_complexity_runtime import setup_factory as setup_factory


def test_empty_assess_task_returns_a_query_not_a_committed_assessment(setup):
    before = copy.deepcopy(complexity_view(setup.binding().run))
    response = setup.invoke("assess_task", {})
    assert response["success"] is True  # the read completed
    assert response["assessment_operation"] == "read"
    assert response["assessment_submitted"] is False
    assert response["complexity"]["status"] == "unknown"
    assert response["assessment_submission"]["required_fields"] == [
        "assessment", "expected_revision", "observation_digest",
    ]
    assert response["assessment_submission"]["expected_revision"] == before["revision"]
    assert response["assessment_submission"]["observation_digest"] == before["observation_digest"]
    assert response["available_direct_actions"] == []
    assert complexity_view(setup.binding().run) == before


def test_empty_assessment_feedback_crosses_original_mcp_wire(setup):
    from fastapi.testclient import TestClient

    from tests.test_application.test_xiaox_mcp_tools import (
        MCP_PATH,
        _initialize_mcp,
        _mcp_app,
        _tool_call,
    )

    app, headers = _mcp_app(setup)
    with TestClient(app) as client:
        _initialize_mcp(client, MCP_PATH, headers)
        result = _tool_call(client, headers, 1, "assess_task")
    assert result["isError"] is False
    response = result["structuredContent"]
    assert response["assessment_operation"] == "read"
    assert response["assessment_submitted"] is False
    assert response["complexity"]["status"] == "unknown"
    assert response["assessment_submission"]["observation_digest"] == response["complexity"]["observation_digest"]
    assert response["available_direct_actions"] == []


def test_direct_employee_guidance_only_reflects_existing_host_fast_path(setup):
    from app.application.agent_runtime.task_complexity import (
        _available_direct_actions,
        execution_advice,
    )

    run = setup.binding().run
    binding = SimpleNamespace(run=run, context={})
    facts = {
        "can_delegate": True, "available_tools": ["employee.execute"],
        "tool_risks": {"employee.execute": "medium"}, "unknown_effects": 0, "external_wait": 0,
        "remaining_cost_units": 10, "remaining_active_seconds": 60,
    }
    spec = SimpleNamespace(tool_id="employee", action="execute",
                           is_read_only_call=lambda p: False)
    assert execution_advice(binding, spec, {}) is None
    assert _available_direct_actions(binding, facts) == [{
        "tool_id": "employee", "action": "execute",
        "requires_published_contract": True, "authorization_unchanged": True,
    }]
    assert _available_direct_actions(binding, {**facts, "can_delegate": False}) == []
    assert _available_direct_actions(binding, {**facts, "available_tools": []}) == []
    assert _available_direct_actions(binding, {**facts, "tool_risks": {"employee.execute": "high"}}) == []
    assert _available_direct_actions(binding, {**facts, "unknown_effects": 1}) == []
    assert _available_direct_actions(binding, {**facts, "external_wait": 1}) == []
    assert _available_direct_actions(binding, {**facts, "remaining_cost_units": 0}) == []
    binding.context["_runtime_execution_mode"] = "plan"
    assert _available_direct_actions(binding, facts) == []
    binding.context.clear()
    run.metadata["task_complexity_reassessment"] = True
    assert _available_direct_actions(binding, facts) == []
    assert execution_advice(binding, spec, {})["error_code"] == "complexity_assessment_required"
    run.metadata.pop("task_complexity_reassessment")
    run.metadata["ai_cost_budget_exceeded"] = True
    assert _available_direct_actions(binding, facts) == []
    run.metadata.pop("ai_cost_budget_exceeded")
    run.metadata[KEY]["status"] = "blocked"
    assert _available_direct_actions(binding, facts) == []
    assert execution_advice(binding, spec, {})["error_code"] == "complexity_assessment_required"
