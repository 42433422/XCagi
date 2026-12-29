"""MCP and SQL hierarchy boundaries, without real-model acceptance claims."""

from __future__ import annotations

import copy
import time

import pytest
from jsonschema import Draft202012Validator

from app.domain.task_lifecycle.replanning import (
    CRITIC_KEY,
    DECISIONS_KEY,
    FEATURE_SCHEMA,
    STRATEGIES,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.hierarchy_tools import _hierarchy_strategy_history
from app.infrastructure.xiaox.tools import XiaoxToolBridge, mcp_tool_definitions
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_binding import binding_error
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup

PREDICT = "app.neuro_bus.routing.policy_nn.predict_replanning_outcomes"


def _invoke(setup, operation, arguments):
    return setup.bridge.invoke(setup.grant.mcp_token, operation, arguments)


def _advice(setup):
    return _invoke(setup, "task_plan_read", {})["strategy_advice"]


def _proposal(setup, names=("inspect",), **node_fields):
    row = _invoke(setup, "capability_describe", {"tool_id": "customers", "action": "query"})["capability"]
    return {
        "expected_version": 0,
        "reason": "One capability resolves the goal",
        "strategy": "direct",
        "nodes": [
            {
                "node_id": name,
                "goal": "Inspect customer records" if name == "inspect" else f"Find customer {name}",
                "kind": "atomic",
                "covers": ["original"],
                "capability": {key: row[key] for key in ("tool_id", "action", "schema_digest")},
                **node_fields,
            }
            for name in names
        ],
    }


def test_live_scope_before_plan_commit(bridge_setup, monkeypatch):
    from unittest.mock import Mock

    valid = _proposal(bridge_setup, ("inspect", "other"))
    check = Mock(wraps=bridge_setup.bridge.authorized_action_spec)
    monkeypatch.setattr(bridge_setup.bridge, "authorized_action_spec", check)
    for field, value, code in [
        ("schema_digest", "0" * 64, "schema_changed"),
        ("tool_id", "unregistered", "capability_not_found"),
    ]:
        invalid = copy.deepcopy(valid)
        invalid["nodes"][-1]["capability"] = {**invalid["nodes"][-1]["capability"], field: value}
        with binding_error(code):
            _invoke(bridge_setup, "task_plan_revise", invalid)
    assert "runtime_hierarchy" not in bridge_setup.store.get(bridge_setup.run.run_id).run.metadata
    result = _invoke(bridge_setup, "task_plan_revise", valid)
    # One lookup for a bad digest, two for different tools, one per prepare and commit.
    assert check.call_count == 5
    assert result["success"] and not result["verified"] and result["planning_only"]
    assert result["hierarchy"]["version"] == 1 and not result["hierarchy"]["completed"]


@pytest.fixture
def sibling_reads(bridge_setup):
    names = ("lookup", "refine", "finish", "later")
    proposal = _proposal(bridge_setup, names)
    proposal["nodes"][-1]["depends_on"] = ["refine"]
    _invoke(bridge_setup, "task_plan_revise", proposal)
    capability = proposal["nodes"][0]["capability"]
    return {k: dict(capability, params={"keyword": k}, goal_node_id=k) for k in names}


def test_sibling_reads_keep_live_dependency_and_budget_checks(bridge_setup, monkeypatch, sibling_reads):
    store, grant, args = bridge_setup.store, bridge_setup.grant, sibling_reads
    generation = grant.binding.metadata["generation"]

    def claim(name):
        return store.claim_call(
            grant.binding.run_id, name, read_only=True, generation=generation, **args[name]
        )

    ids = []
    for name in ("lookup", "refine"):
        result = _invoke(bridge_setup, "execute_action", args[name])
        assert result["verified"]
        ids.append(result["run_id"])
    assert not claim("lookup")[1]  # Alias shares its original read.
    many, get = store.repository.get_many, store.repository.get
    batches = []

    def read_many(keys):
        batches.append(sorted(keys))
        rows = many(keys)
        if len(batches) == 1:
            rows[ids[0]].metadata["runtime_context"]["tenant_id"] = "another"
        elif len(batches) == 3:
            rows.pop(ids[1])  # Budget fence must not reuse the earlier observation.
        return rows

    monkeypatch.setattr(store.repository, "get_many", read_many)
    for code in ("owner_changed", "subtask_budget_unknown"):
        with binding_error(code):
            claim("finish")
    with monkeypatch.context() as patch:
        patch.setattr(store.repository, "get", lambda key: None if key == ids[1] else get(key))
        with binding_error("hierarchy_dependency_pending"):
            claim("later")
    assert batches == [sorted(ids)] * 3
    monkeypatch.setattr(store.repository, "get_many", None)
    assert claim("finish")[1]


@pytest.mark.parametrize(
    "node, error",
    [
        ("refine", None),
        ("missing", "hierarchy_capability_mismatch"),
        ("later", "hierarchy_dependency_pending"),
    ],
)
def test_repeated_customer_query_respects_goal_binding(bridge_setup, sibling_reads, node, error):
    def read(goal, identity):
        args = dict(sibling_reads["lookup"], goal_node_id=goal, call_id=identity)
        return _invoke(bridge_setup, "execute_action", args)

    first = read("lookup", "a")
    assert first["verified"]
    if error:
        with binding_error(error):
            read(node, "b")
        assert set(bridge_setup.store.get(bridge_setup.run.run_id).metadata["calls"]) == {"a"}
        return
    second = read(node, "b")
    assert second["call_id"] == "b" and second["verified"] and second["run_id"] != first["run_id"]
    assert bridge_setup.store.get(bridge_setup.run.run_id).metadata["calls"]["b"]["goal_node_id"] == node
    assert read(node, "b")["run_id"] == second["run_id"]
    with binding_error("hierarchy_call_conflict"):
        read(node, "a")
    assert len(bridge_setup.store.repository.list_recent()) == 3


def test_repeated_customer_query_cannot_rebind_an_occupied_id(bridge_setup, mocker):
    capability = _proposal(bridge_setup)["nodes"][0]["capability"]

    def read(keyword, identity):
        args = dict(capability, params={"keyword": keyword}, call_id=identity)
        return _invoke(bridge_setup, "execute_action", args)

    first, second = read("lookup", "a"), read("refine", "b")
    assert first["verified"] and second["verified"]
    assert read("lookup", "a")["duplicate_suppressed"]
    with binding_error("call_conflict"):
        read("lookup", "b")
    many = mocker.patch.object(bridge_setup.store.repository, "get_many", return_value={})
    with binding_error("subtask_budget_unknown"):
        read("finish", "c")
    assert many.call_count == 1 and set(many.call_args.args[0]) == {first["run_id"], second["run_id"]}
    assert set(bridge_setup.store.get(bridge_setup.run.run_id).metadata["calls"]) == {"a", "b"}


def test_original_obligations_are_read_back_before_declaring_local_acceptance(bridge_setup):
    before = bridge_setup.store.get(bridge_setup.run.run_id).run
    original = copy.deepcopy(before.metadata["runtime_goal_contract"]["obligations"]["goals"])
    read = _invoke(bridge_setup, "task_plan_read", {})
    assert read["original_obligations"] == original
    assert read["original_obligations_status"] == "frozen"
    assert all(row["acceptance"] and row["source_id"] for row in read["original_obligations"])
    proposal = _proposal(bridge_setup)
    proposal["requirements"] = [
        {"requirement_id": row["goal_id"], "source": row["source"]} for row in original
    ]
    proposal["nodes"][0]["covers"] = [row["goal_id"] for row in original]
    _invoke(bridge_setup, "task_plan_revise", proposal)
    after = bridge_setup.store.get(bridge_setup.run.run_id).run
    decision = after.metadata["replanning_decisions"][-1]
    assert decision["local_contract"]["status"] == "available"
    assert decision["local_contract"]["goal_ids"] == sorted(row["goal_id"] for row in original)
    assert after.metadata["xiaox_runtime"]["calls"] == {}
    assert not after.metadata.get("replanning_local_outcomes")
    assert after.metadata["runtime_goal_contract"] == before.metadata["runtime_goal_contract"]


def test_unbound_action_cannot_bypass_plan(bridge_setup):
    proposal = _proposal(bridge_setup)
    _invoke(bridge_setup, "task_plan_revise", proposal)
    args = {**proposal["nodes"][0]["capability"], "call_id": "bypass", "params": {}}
    with pytest.raises(XiaoxBindingError):
        _invoke(bridge_setup, "execute_action", args)
    assert bridge_setup.store.get(bridge_setup.run.run_id).metadata["calls"] == {}
    assert len(bridge_setup.store.repository.list_recent()) == 1


def test_scoped_paging_does_not_dispatch(bridge_setup, monkeypatch):
    proposal = _proposal(bridge_setup, [f"q{i}" for i in range(5)])
    _invoke(bridge_setup, "task_plan_revise", proposal)
    calls = []
    monkeypatch.setattr(bridge_setup.bridge.orchestrator, "execute_dispatched_run", calls.append)
    seen, offset, digests = set(), 0, set()
    while offset is not None:
        page = _invoke(bridge_setup, "task_plan_read", {"offset": offset, "limit": 2})["hierarchy"]
        seen.update(page["nodes"])
        digests.add(page["digest"])
        offset = page["next_offset"]
    assert seen == {"root", *(f"q{i}" for i in range(5))}
    assert len(digests) == 1 and calls == []
    for args in ({"run_id": "another-owner"}, {"limit": True}):
        with pytest.raises(XiaoxBindingError):
            _invoke(bridge_setup, "task_plan_read", args)


def test_context_narrowing_retains_authority(bridge_setup):
    def populate(run, _metadata):
        run.metadata["runtime_context"].update(
            task_facts={"customer": "needed"},
            knowledge_context={"other": "private"},
            chat_approval_mode="manual",
        )

    bridge_setup.store.update(bridge_setup.run.run_id, populate)
    proposal = _proposal(bridge_setup, context_keys=["task_facts"])
    _invoke(bridge_setup, "task_plan_revise", proposal)
    current = bridge_setup.store.get(bridge_setup.run.run_id)
    call, created = bridge_setup.store.claim_call(
        bridge_setup.run.run_id,
        "bound",
        **proposal["nodes"][0]["capability"],
        params={},
        read_only=True,
        generation=current.metadata["generation"],
        goal_node_id="inspect",
    )
    context = XiaoxToolBridge._child_context(current, call)
    assert created and context["task_facts"] == {"customer": "needed"}
    assert "knowledge_context" not in context
    for key in ("tenant_id", "user_id", "_actor_authorization", "chat_approval_mode"):
        assert context[key] == current.context[key]
    assert context["goal_node_id"] == "inspect"
    assert context["hierarchy_parent_node_id"] == "root" and context["hierarchy_plan_version"] == 1


@pytest.mark.parametrize("tool_id, action", [
    ("employee", "execute"), ("excel_analysis", "read"), ("excel_analysis", "structure"),
])
def test_generic_action_keeps_goal_identity_out_of_business_params(
    bridge_setup, monkeypatch, tool_id, action,
):
    setup, captured = bridge_setup, []

    def execute(_binding, args):
        captured.append(args)
        return {"success": False, "verified": False, "status": "not_started"}

    monkeypatch.setattr(setup.bridge, "_execute", execute)
    _invoke(
        setup, "execute_action",
        {
            "tool_id": tool_id, "action": action, "call_id": "a", "schema_digest": "f" * 64,
            "goal_node_id": "inspect", "params": {"input": {}},
        },
    )
    assert captured[0]["goal_node_id"] == "inspect" and "goal_node_id" not in captured[0]["params"]


def test_strict_schema_allows_one_node_and_rejects_authority_flags():
    tools = {tool.name: tool for tool in mcp_tool_definitions()}
    validator = Draft202012Validator(tools["task_plan_revise"].input_schema)
    proposal = {
        "expected_version": 0,
        "reason": "Refine one goal",
        "nodes": [
            {
                "node_id": "discover",
                "goal": "Check requirements",
                "kind": "composite",
                "covers": ["original"],
            }
        ],
    }
    assert not list(validator.iter_errors(proposal))
    assert list(validator.iter_errors({**proposal, "approved": True}))
    assert "goal_node_id" in tools["execute_action"].input_schema["properties"]


def test_unverified_plan_history_cannot_bypass_original_run_scope(bridge_setup):
    _invoke(bridge_setup, "task_plan_revise", _proposal(bridge_setup))
    history, status = _hierarchy_strategy_history(bridge_setup.bridge, bridge_setup.store.get(bridge_setup.run.run_id))
    assert history == [] and status["count"] == 0
    prior = bridge_setup.store.repository.get(bridge_setup.run.run_id)
    prior.status = "failed"
    bridge_setup.store.repository.save(prior)
    current = copy.deepcopy(bridge_setup.store.get(bridge_setup.run.run_id))
    current.run.run_id = "current-task"
    with binding_error("binding_missing"):
        _hierarchy_strategy_history(bridge_setup.bridge, current)


def test_native_history_reports_readback_failure_without_publishing_untrusted_advice(
    bridge_setup, monkeypatch
):
    _invoke(bridge_setup, "task_plan_revise", _proposal(bridge_setup))
    bridge_setup.store.update(
        bridge_setup.run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 10)
    )
    monkeypatch.setattr(bridge_setup.bridge, "visible_actions", lambda *_: [])

    def unavailable(**_):
        raise TypeError("private evidence must stay in original SQL")

    monkeypatch.setattr("app.application.neuro_learning.recall_replanning_experiences", unavailable)
    result = _invoke(bridge_setup, "task_plan_read", {})
    assert result["strategy_history"] == []
    assert result["strategy_history_recall"] == {
        "status": "BLOCKED",
        "reason": "TypeError",
        "count": 0,
    }


def test_native_history_current_action_change_withholds_the_old_scope(bridge_setup, monkeypatch):
    from types import SimpleNamespace

    bridge_setup.store.update(
        bridge_setup.run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 10)
    )
    current = bridge_setup.store.get(bridge_setup.run.run_id)
    calls = []

    def actions(*_):
        calls.append(True)
        return [SimpleNamespace(tool_id="customers", action="query")] if len(calls) == 1 else []

    monkeypatch.setattr(bridge_setup.bridge, "visible_actions", actions)
    monkeypatch.setattr(
        "app.application.neuro_learning.recall_replanning_experiences",
        lambda **_: [{"source_event_id": "withheld"}],
    )
    history, status = _hierarchy_strategy_history(bridge_setup.bridge, current)
    assert history == [] and status["reason"] == "current_action_scope_changed"


def _critic_identity(version):
    return {
        "purpose": "replanning",
        "feature_schema": FEATURE_SCHEMA,
        "policy_version": version,
        "weights_sha256": "a" * 64 if version == "original" else "b" * 64,
    }


def _prediction(identity):
    return {
        **identity,
        "outcome_predictions": dict.fromkeys(STRATEGIES, 0.5),
        "behavior_probability": None,
        "evidence_level": "MODEL_ASSERTION",
    }


def test_native_plan_reads_pin_approved_critic_and_honor_revocation(bridge_setup, monkeypatch):
    setup, seen = bridge_setup, []
    active = "original"
    revoked = False

    def predict(features, *, scope, policy_version=None):
        seen.append((scope, policy_version))
        assert len(features) == 16
        if revoked:
            return None
        return _prediction(_critic_identity(policy_version or active))

    monkeypatch.setattr(PREDICT, predict)
    first = _advice(setup)
    assert first["status"] == "ADVISORY" and first["permission_granted"] is False
    active = "replacement"
    again = _advice(setup)
    assert again["policy_version"] == first["policy_version"] == "original"
    assert again["pin_sha256"] == first["pin_sha256"]
    revoked = True
    blocked = _advice(setup)
    assert blocked["status"] == "BLOCKED" and "outcome_predictions" not in blocked
    assert len({scope for scope, _ in seen}) == 1
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}


def test_absent_critic_stays_disabled_for_inflight_plan(bridge_setup, monkeypatch):
    monkeypatch.setattr(PREDICT, lambda *_args, **_kwargs: None)
    first = _advice(bridge_setup)
    assert first["status"] == "UNAVAILABLE"

    def unexpected(*_args, **_kwargs):
        raise AssertionError("a rollout must not change the in-flight absence pin")

    monkeypatch.setattr(PREDICT, unexpected)
    assert _advice(bridge_setup) == first


@pytest.mark.parametrize("approved", [True, False])
def test_first_direct_revision_pins_critic_before_original_decision(
    bridge_setup, monkeypatch, approved
):
    identity = _critic_identity("original")

    def predict(_features, *, scope, policy_version=None):
        assert scope and policy_version in {None, "original"}
        return _prediction(identity) if approved else None

    monkeypatch.setattr(PREDICT, predict)
    result = _invoke(bridge_setup, "task_plan_revise", _proposal(bridge_setup))
    run = bridge_setup.store.get(bridge_setup.run.run_id).run
    pin, decision = run.metadata[CRITIC_KEY], run.metadata[DECISIONS_KEY][0]
    assert pin["identity"] == (identity if approved else None)
    assert decision["critic_pin_sha256"] == pin["sha256"]
    pin_ordinal = next(
        index
        for index, event in enumerate(run.events, 1)
        if event.event_type == "runtime.replanning_critic.pinned"
    )
    assert pin_ordinal < decision["event_sequence"]
    assert result["strategy_advice"]["status"] == ("ADVISORY" if approved else "UNAVAILABLE")

    def revoked(*_args, **_kwargs):
        if not approved:
            raise AssertionError("a previously absent critic must not adopt a new rollout")
        return None

    monkeypatch.setattr(PREDICT, revoked)
    later = _advice(bridge_setup)
    assert later["status"] == ("BLOCKED" if approved else "UNAVAILABLE")
    assert bridge_setup.store.get(bridge_setup.run.run_id).run.metadata[CRITIC_KEY] == pin


def test_employee_append_preserves_started_and_unissued_nodes(trusted_actor, monkeypatch, tmp_path):
    from tests.test_application.test_xiaox_tools import _make_bridge

    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read", customer_names=("lookup",),
        extra_permissions=("employee.execute",),
    )
    plan = _proposal(setup, ("lookup", "later"))
    _invoke(setup, "task_plan_revise", plan)
    lookup = _invoke(setup, "execute_action", {
        **plan["nodes"][0]["capability"], "params": {"keyword": "lookup"}, "goal_node_id": "lookup",
    })
    assert lookup["verified"]
    before = setup.store.get(setup.run.run_id).run.metadata["runtime_hierarchy"]
    spec = _invoke(setup, "capability_describe", {"tool_id": "employee", "action": "execute"})["capability"]
    review = {
        "node_id": "review", "goal": "Review the customer lookup", "depends_on": ["lookup"],
        "kind": "atomic", "covers": ["original"],
        "capability": {key: spec[key] for key in ("tool_id", "action", "schema_digest")},
    }
    append = {"expected_version": 1, "append_employees": True, "reason": "Review", "nodes": [review]}
    for node in (dict(review, node_id="later"), dict(review, capability=plan["nodes"][0]["capability"])):
        with binding_error("hierarchy_append_invalid"):
            _invoke(setup, "task_plan_revise", dict(append, nodes=[node]))
    result = _invoke(setup, "task_plan_revise", append)
    assert result["planning_only"] and not result["verified"]
    assert _invoke(setup, "task_plan_revise", append)["hierarchy"]["version"] == 2
    current = setup.store.get(setup.run.run_id)
    after = current.run.metadata["runtime_hierarchy"]
    assert before["nodes"].items() <= after["nodes"].items()
    assert after["execution_dependencies"]["review"] == ["lookup"]
    assert list(current.metadata["calls"]) == [lookup["call_id"]]
    with binding_error("call_missing"):
        _invoke(setup, "task_evidence", {"call_ids": [lookup["call_id"]]})

    receipt = _invoke(setup, "execute_action", {
        **review["capability"], "goal_node_id": "review",
        "params": {"employee_id": "xc-smart-accountant", "task": "Review customer lookup"},
    })
    assert receipt["pending_approval"] and not receipt["verified"]
    batch = _invoke(setup, "task_evidence", {"call_ids": [receipt["call_id"]]})
    assert batch["status"] == "waiting" and not batch["verified"] and batch["verified_count"] == 0
    assert batch["receipts"][0]["run_id"] == receipt["run_id"]
    assert batch["receipts"][0]["pending_approval"]
    assert len(setup.store.repository.list_recent()) == 3


def test_employee_receipt_group_is_scoped_to_verified_original_calls():
    from xcagi_core import employee_wait_summary

    tool = next(tool for tool in mcp_tool_definitions() if tool.name == "task_evidence")
    validator = Draft202012Validator(tool.input_schema)
    assert validator.is_valid({"call_id": "a"})
    assert validator.is_valid({"call_ids": ["a", "b"]})
    for ids in ([], ["a", "a"], ["a", None], ["a"] * 33):
        assert not validator.is_valid({"call_ids": ids})
    assert not validator.is_valid({"call_id": "a", "call_ids": ["b"]})
    done = ("completed", True)
    assert employee_wait_summary([done, done]) == ("completed", 2)
    assert employee_wait_summary([done, ("completed", False)]) == ("unknown", 1)
    assert employee_wait_summary([done, ("waiting_user", False)]) == ("waiting", 1)
    assert employee_wait_summary([done, ("failed", False)]) == ("partial", 1)


def test_planned_refusals_leave_only_safe_diagnostic_identity(bridge_setup, caplog):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    proposal = _proposal(bridge_setup, ("lookup", "other"))
    _invoke(bridge_setup, "task_plan_revise", proposal)
    cap = proposal["nodes"][0]["capability"]
    marker = "synthetic-hidden-argument"
    args = {**cap, "goal_node_id": "lookup", "params": {"keyword": marker}}
    with caplog.at_level("WARNING", logger="app.infrastructure.xiaox.tools"):
        with binding_error("schema_changed"):
            _invoke(bridge_setup, "execute_action", {**args, "schema_digest": "0" * 64})
        refused = _invoke(bridge_setup, "execute_action", {**args, "params": {"keyword": [marker]}})
        assert refused["success"] is False
        # Missing node remains unbound; the caller cannot invent a logged identity.
        with pytest.raises(XiaoxBindingError):
            _invoke(bridge_setup, "execute_action", {**args, "goal_node_id": marker})
        with binding_error("identity_override"):
            _invoke(bridge_setup, "execute_action", {**args, "params": {"_private": marker}})
        bridge_setup.bridge.reject_invalid_schema(
            bridge_setup.grant.mcp_token, "execute_action",
            {"success": False, "status": "not_started", "error_code": marker},
        )
        for code in ("waiting_user", "call_in_progress"):
            bridge_setup.bridge.reject_invalid_schema(
                bridge_setup.grant.mcp_token, "execute_action",
                {"success": False, "status": "not_started", "error_code": code},
            )
    logs = [r.getMessage() for r in caplog.records if "planned_action_failed" in r.getMessage()]
    assert len(logs) == 7, logs
    node_ref = canonical_digest("lookup")[:16]
    assert all("run=" + bridge_setup.run.run_id in log for log in logs)
    assert f"tool=customers action=query node_ref={node_ref} code=schema_changed" in logs[0]
    assert f"node_ref={node_ref} code={refused['error_code']}" in logs[1]
    assert "node_ref=unbound" in logs[2]
    assert f"node_ref={node_ref} code=identity_override" in logs[3]
    assert "tool=unbound action=unbound node_ref=unbound code=other_refusal" in logs[4]
    assert [log.rsplit("code=", 1)[-1] for log in logs[5:]] == [
        "waiting_user", "call_in_progress",
    ]
    assert marker not in "\n".join(logs)
    assert bridge_setup.store.get(bridge_setup.run.run_id).metadata["calls"] == {}
