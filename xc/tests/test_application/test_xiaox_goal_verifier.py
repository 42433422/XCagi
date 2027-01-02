"""Independent goal decisions bound to original requests and host business receipts."""

from __future__ import annotations

import copy
import json

import pytest

from app.application.agent_runtime.goal_verifier import _review_evidence_view
from app.application.agent_runtime.goal_verifier import verify_runtime_goal as verify_runtime_goal
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_report_coverage,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal as goal
from tests.fixtures.xiaox_goal_review import receipt as receipt
from tests.fixtures.xiaox_goal_review import response as response
from tests.fixtures.xiaox_goal_review import review as review
from tests.fixtures.xiaox_goal_review import verifier as verifier


def _freeze_goals(verifier, kind, *sources, **contract_options):
    run = verifier.run
    run.metadata["runtime_goal_contract"] = build_goal_contract(run, **contract_options)
    targets = sources or (run.message,)
    verifier.freeze(*({"source": source, "kind": kind} for source in targets))
    verifier.rows = []


def _review_payload(request):
    envelope = json.loads(request.content)
    return json.loads(envelope["input"][1]["content"])


def _refresh_digest(report):
    report["report_digest"] = canonical_digest(
        {key: value for key, value in report.items() if key != "report_digest"}
    )


def _verify_goals(verifier, *goals, **options):
    verifier.replies = [response(review(*goals, **options))]
    return verifier.verify()


def test_review_evidence_keeps_business_facts_without_duplicate_transport_metadata():
    row = {
        "evidence_id": "child-1",
        "tool_id": "employee",
        "action": "execute",
        "params": {"employee_id": "reader", "input": {"file_path": "owned-file"}},
        "read_only": True,
        "state": "completed",
        "receipt": {
            "success": True,
            "verified": True,
            "status": "completed",
            "message": "已回读",
            "verification": {
                "status": "verified",
                "accepted": True,
                "steps": [
                    {
                        "status": "verified",
                        "accepted": True,
                        "code": "checked",
                        "checks": [
                            {
                                "source": "run_artifact",
                                "status": "passed",
                                "evidence": {"sha256": "a" * 64},
                            }
                        ],
                        "credential_scope_sha256": "private-scope",
                    },
                ],
            },
            "tool_calls": [
                {
                    "tool_id": "employee",
                    "action": "execute",
                    "status": "completed",
                    "params": {"employee_id": "reader", "input": {"file_path": "owned-file"}},
                    "output": {"success": True, "data": {"sheet": "Sales", "cell": "=SUM(A1:A3)"}},
                    "error": "",
                    "metadata": {"credential": "private-token"},
                }
            ],
            "artifacts": [
                {
                    "artifact_id": "artifact-1",
                    "artifact_type": "file",
                    "name": "result.xlsx",
                    "uri": "/api/agent/runs/child-1/artifacts/artifact-1",
                    "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "metadata": {"sha256": "a" * 64, "owner_user_id": "private-owner"},
                }
            ],
        },
    }
    view = _review_evidence_view([row])[0]
    serialized = json.dumps(view, ensure_ascii=False)
    assert "=SUM(A1:A3)" in serialized and "artifact-1" in serialized
    assert '"status": "verified"' in serialized
    assert all(
        secret not in serialized for secret in ("private-token", "private-scope", "private-owner")
    )
    assert len(serialized) < len(json.dumps(row, ensure_ascii=False))


def _review_reply(verifier, message, output, *, kind="reply"):
    verifier.run.message = message
    _freeze_goals(verifier, "reply")
    verifier.output = output
    return _verify_goals(verifier, goal(message, kind=kind, evidence_ids=["response"]))


@pytest.mark.parametrize(
    ("deliverable", "kind", "accepted"),
    [
        ("action_plan", "reply", True),
        ("action_plan", "planned_action", False),
        ("action_plan", "read", False),
        ("action_plan", "write", False),
        (None, "planned_action", False),
    ],
)
def test_planned_actions_are_bound_to_the_requested_deliverable(
    verifier, trusted_actor, deliverable, kind, accepted
):
    verifier.run.metadata["runtime_context"] = trusted_actor(user_id=71, tenant_id=7).context
    if deliverable:
        verifier.run.metadata["runtime_requested_deliverable"] = deliverable
    report = _review_reply(
        verifier, "写出库存盘点方案", "按仓位列清单，逐项记录实点数，比较账面数并复核差异。", kind=kind
    )
    assert report["accepted"] is accepted
    assert verifier.classify(report)[1]["business_completed"] is False


@pytest.mark.parametrize("variant", ["visible", "different_path", "unknown_id", "read"])
def test_manual_plan_routes_are_bound_to_frozen_display_context(verifier, trusted_actor, variant):
    verifier.run.metadata["runtime_context"] = trusted_actor(user_id=71, tenant_id=7).context
    verifier.run.message = "给我查看待办列表的能力方案"
    verifier.run.metadata["runtime_requested_deliverable"] = "action_plan"
    entry = {"id": "pending", "kind": "page", "label": "待办", "breadcrumb": ["工作台"]}
    _freeze_goals(
        verifier, "planned_action", context_evidence=[{"source": "desktop_navigation", "entries": [entry]}]
    )
    path = "设置 → 待办" if variant == "different_path" else "工作台 → 待办"
    verifier.output = f"从「{path}」查看当前账号的待办列表。只读，无需审批。"
    reference = {
        **goal(
            verifier.run.message,
            kind="read" if variant == "read" else "planned_action",
            evidence_ids=["response"],
        ),
        "planned_navigation": [
            {
                "navigation_id": "foreign" if variant == "unknown_id" else "pending",
                "response_excerpt": path,
            }
        ],
    }
    report = _verify_goals(verifier, reference)
    assert report["accepted"] is (variant == "visible"), report["feedback"]
    evidence = _review_payload(verifier.requests[0])
    schema = evidence["output_schema"]["$defs"]
    assert evidence["desktop_navigation"] == [entry]
    assert "read" not in schema["GoalAssessment"]["properties"]["kind"]["enum"]
    assert schema["PlannedNavigation"]["properties"]["navigation_id"]["enum"] == ["pending"]
    assert not report.get("plan_capabilities")
    assert verifier.classify(report)[1]["business_completed"] is False


@pytest.mark.parametrize(
    "failure",
    [
        "",
        "unknown",
        "denied",
        "tenant",
        "params",
        "approval",
        "quote",
        "cycle",
        "wrong_adapter",
        "ambiguous_adapter",
    ],
)
def test_business_plan_validates_current_contract_without_executing(
    verifier, trusted_actor, monkeypatch, failure
):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["customer.view", "customer.edit"])
    verifier.run.user_id = str(actor.user_id)
    verifier.run.message = "给出查询并创建客户的工具方案"
    verifier.run.metadata.update(
        runtime_context=actor.context, runtime_requested_deliverable="action_plan"
    )
    if failure == "tenant":
        verifier.run.metadata["runtime_context"] = {**actor.context, "tenant_id": 999999}
    if failure == "denied":
        verifier.run.metadata["xiaox_runtime"]["allowed_actions"] = ["customers.query"]
        verifier.run.metadata["runtime_allowed_actions"] = ["customers.query"]
    _freeze_goals(verifier, "planned_action")
    source = {
        **goal(verifier.run.message, kind="planned_action", evidence_ids=["response"]),
        "planned_calls": [
            {
                "node_id": "find",
                "tool_id": "customers",
                "action": "query",
                "params": {"keyword": "fixture"},
                "response_excerpt": "customers.query",
                "depends_on": ["create"] if failure == "cycle" else [],
                "approval_required": False,
            },
            {
                "node_id": "create",
                "tool_id": "customers",
                "action": "create",
                "params": {}
                if failure == "params"
                else {"unit_name": "{{find.data[0].unit_name}}"},
                "response_excerpt": "customers.create",
                "depends_on": ["find"],
                "approval_required": failure != "approval",
            },
        ],
    }
    quoted = "`mcp__xcmax__execute_action`，`tool_id=customers`、`action=query`"
    if failure == "wrong_adapter":
        quoted = quoted.replace("execute_action", "capability_describe")
    if failure == "ambiguous_adapter":
        quoted += "，另一个 action=create"
    source["planned_calls"][0]["response_excerpt"] = quoted
    verifier.output = f"先 {quoted} 查重，再 customers.create 创建，需审批。"
    if failure == "unknown":
        verifier.output = verifier.output.replace("customers.create", "customers.new_fixture")
        source["planned_calls"][1].update(
            action="new_fixture", response_excerpt="customers.new_fixture"
        )
    if failure == "quote":
        verifier.output = verifier.output.replace("customers.create", "customers.creates")
    report = _verify_goals(verifier, source)
    assert report["accepted"] is (not failure), report["feedback"]
    if failure == "denied":
        schema = _review_payload(verifier.requests[0])["output_schema"]
        assert schema["$defs"]["PlannedToolCall"]["oneOf"] == [
            {"properties": {"tool_id": {"const": "customers"}, "action": {"enum": ["query"]}}}
        ]
    status, result = verifier.classify(report)
    assert status == ("blocked" if failure else "completed")
    assert result["business_completed"] is False
    assert verifier.run.metadata["xiaox_runtime"].get("calls", {}) == {}
    if not failure:
        assert len(report["plan_capabilities"]) == 2
        verifier.run.metadata["runtime_goal_verification"] = copy.deepcopy(report)
        verifier.run.metadata["xiaox_runtime"]["allowed_actions"] = ["customers.query"]
        verifier.replies = [response(review(source))]
        assert verifier.verify()["accepted"] is False
        report.pop("plan_capabilities")
        _refresh_digest(report)
        assert verifier.classify(report)[0] == "blocked"


@pytest.mark.parametrize("failure", ["tenant", "expired", "missing_binding"])
def test_plan_catalog_auth_failure_preserves_unaccepted_receipt_without_model(
    verifier, trusted_actor, failure
):
    from datetime import timedelta

    from app.db.models.user import Session
    from app.utils.time import utc_now_naive

    verifier.run.message = "列出当前账号可用的工具方案"
    actor = trusted_actor(user_id=71, tenant_id=7)
    context = dict(actor.context)
    if failure == "tenant":
        context["tenant_id"] = "999999"
    elif failure == "missing_binding":
        context.pop("_actor_authorization", None)
    else:
        with actor.factory.begin() as db:
            session = db.get(Session, actor.session_row_id)
            session.expires_at = utc_now_naive() - timedelta(seconds=1)
    verifier.run.metadata.update(
        runtime_context=context, runtime_requested_deliverable="action_plan"
    )
    _freeze_goals(verifier, "planned_action")
    report = verifier.verify()
    assert report["accepted"] is False
    assert report["error_code"] == "permission_denied"
    assert report["status"] == "unavailable"
    assert verifier.requests == []
    assert verifier.run.metadata["xiaox_runtime"].get("calls", {}) == {}
    assert verifier.classify(report)[1]["business_completed"] is False


def test_all_original_goals_need_independent_receipts(verifier):
    verifier.rows = verifier.rows[:1]
    report = _verify_goals(
        verifier,
        goal(),
        goal("再查询second", goal_id="second", status="unmet", evidence_ids=[]),
        feedback="还没有second的查询回执",
    )
    assert report["status"] == "needs_work" and not report["accepted"]
    state, result = verifier.classify(report)
    assert state == "blocked" and not result["business_completed"]
    assert "second" in result["verification_feedback"]
    assert not verifier.classify(None)[1]["ok"]


@pytest.mark.parametrize(
    "wrapper", ["{}", "```json\n{}\n```", "```\n{}\n```", " \n```JSON\n{}\n```\n "]
)
def test_verified_report_binds_all_goals_and_uses_only_scoped_gateway(verifier, wrapper):
    raw = json.dumps(review(goal(), goal("再查询second", goal_id="second")))
    verifier.replies = [response({}, text=wrapper.format(raw))]
    report = verifier.verify()
    state, result = verifier.classify(report)
    assert state == "completed" and result["business_completed"]
    assert report["accepted"] and len(report["review"]["goals"]) == 2
    request = verifier.requests[0]
    assert str(request.url).endswith("/api/agent-runtime/xiaox/responses")
    assert request.headers["authorization"] == "Bearer scoped-model-grant"
    body = json.loads(request.content)
    assert body["tools"] == [] and body["store"] is False
    assert body["max_output_tokens"] <= 8000
    assert verifier.client_options[0]["max_retries"] == 0
    assert verifier.client_options[0]["trust_env"] is False
    assert verifier.client_options[0]["redirects"] is False


@pytest.mark.parametrize("mutation", ["params", "receipt", "child", "answer", "output", "report"])
def test_old_report_cannot_cover_changed_evidence_or_answer(verifier, mutation):
    report = _verify_goals(verifier, goal(), goal("再查询second", goal_id="second"))
    if mutation == "params":
        verifier.rows[0]["params"]["target"] = "other"
    elif mutation == "receipt":
        verifier.rows[0]["receipt"]["tool_calls"][0]["output"]["data"] = {"target": "other"}
    elif mutation == "child":
        verifier.rows[0]["child_run_id"] = "different-parent-child"
    elif mutation == "answer":
        verifier.run.add_event(
            "runtime.input_answered", "补答", {"question": "范围", "answer": "只查询first"}
        )
    elif mutation == "output":
        verifier.output = "另一个未经核验的结论"
    else:
        report["accepted"] = False
    assert verifier.classify(report)[0] == "blocked"


@pytest.mark.parametrize("state", ["unknown", "waiting_user", "running"])
def test_unknown_approval_and_active_receipts_preempt_model_verification(verifier, state):
    verifier.rows[0]["state"] = state
    verifier.rows[0]["receipt"]["status"] = state
    report = verifier.verify()
    assert not report["accepted"] and not verifier.requests
    status, result = verifier.classify(report)
    assert (
        status
        == {"unknown": "blocked", "waiting_user": "waiting_user", "running": "running"}[state]
    )
    assert not result["ok"]


def test_unsettled_model_charge_cannot_be_overridden_by_review(verifier):
    verifier.run.metadata["xiaox_runtime"]["model_requests"] = {"pending": {"state": "unknown"}}
    report = verifier.verify()
    assert not verifier.requests
    # e3950725ab keeps confirmed child work separate from unsettled model usage.
    state, result = verifier.classify(report)
    assert state == "blocked" and result["exit_status"] == "partial"
    assert result["verified_operations"] and result["model_reconciliation_required"]
    assert result["reconciliation_required"] and not result["retryable"]
    assert not result["runtime_completed"]

    verifier.rows[0].pop("fingerprint")
    state, result = verifier.classify(report)
    assert state == "blocked" and result["exit_status"] == "unknown"
    assert result["reconciliation_required"] and not result["retryable"]


def test_conflicting_aliases_are_not_multiple_goal_proof(verifier):
    alias = copy.deepcopy(verifier.rows[0])
    alias["params"]["target"] = "second"
    verifier.rows.append(alias)
    report = verifier.verify()
    assert report["error_code"] == "goal_evidence_conflict" and not verifier.requests


@pytest.mark.parametrize(
    "missing", ["fingerprint", "receipt_run_id", "receipt_task_id", "receipt_type"]
)
def test_unbound_child_receipt_is_never_accepted_as_goal_evidence(verifier, missing):
    row = verifier.rows[0]
    if missing == "fingerprint":
        row.pop("fingerprint")
    elif missing == "receipt_run_id":
        row["receipt"].pop("run_id")
    elif missing == "receipt_task_id":
        row["receipt"].pop("task_id")
    else:
        row["receipt"] = ["malformed"]

    report = verifier.verify()
    assert not report["accepted"] and not verifier.requests
    assert report["error_code"] == (
        "goal_evidence_pending" if missing == "receipt_type" else "goal_evidence_conflict"
    )
    status, result = verifier.classify(report)
    assert status == "blocked" and result["business_completed"] is False


def test_claimed_verified_receipt_cannot_override_rejected_host_verification(verifier):
    verifier.rows[0]["receipt"]["verification"] = {
        "protocol": "xcagi.result-verification.v1",
        "status": "inconclusive",
        "accepted": False,
    }
    report = _verify_goals(verifier, goal(), goal("再查询second", goal_id="second"))
    assert report["status"] == "unavailable" and not report["accepted"]
    assert report["error_code"] == "goal_verification_invalid_gap"
    assert "缺少独立核验" in report["feedback"]
    status, result = verifier.classify(report)
    assert status == "blocked" and not result["business_completed"]
    assert result["tool_calls"][0]["success"] is True
    assert result["tool_calls"][0]["verified"] is False
    assert result["verified_operations"] is False


def test_unknown_effect_inside_completed_receipt_blocks_goal_success(verifier):
    verifier.rows[0]["receipt"]["execution"] = {"outcome": "unknown", "committed": True}
    report = verifier.verify()
    assert not report["accepted"] and not verifier.requests
    status, result = verifier.classify(report)
    assert status == "blocked" and result["exit_status"] == "unknown"
    assert result["reconciliation_required"] is True


def test_one_write_receipt_cannot_complete_two_distinct_effects(verifier):
    verifier.run.message = "确认first，再确认second"
    _freeze_goals(verifier, "write", "确认first", "再确认second")
    verifier.rows = [receipt("first", read_only=False)]
    report = _verify_goals(
        verifier,
        goal("确认first", kind="write"),
        goal("再确认second", goal_id="second", kind="write", evidence_ids=["child-first"]),
    )
    assert report["status"] == "unavailable" and "重用" in report["feedback"]
    assert report["error_code"] == "goal_verification_invalid_gap"
    assert verifier.classify(report)[0] == "blocked"


def test_query_cannot_be_write_completion_and_extra_write_is_not_ignored(verifier):
    verifier.run.message = "确认first"
    _freeze_goals(verifier, "write")
    verifier.rows = [receipt("first")]
    verifier.replies = [response(review(goal("确认first", kind="write")))]
    assert not verifier.verify()["accepted"]
    verifier.rows = [receipt("first", read_only=False), receipt("second", read_only=False)]
    verifier.replies = [response(review(goal("确认first", kind="write")))]
    assert "未被原始目标覆盖" in verifier.verify()["feedback"]


def test_known_failed_exploration_can_be_followed_by_verified_success(verifier):
    failed = receipt("failed")
    failed.update(state="failed")
    failed["receipt"].update(status="failed", success=False, verified=False)
    verifier.rows.insert(0, failed)
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    assert verifier.classify(verifier.verify())[0] == "completed"


def test_pure_reply_needs_no_tool_but_does_need_complete_review(verifier):
    report = _review_reply(verifier, "解释库存是什么意思", "库存是当前持有的货物数量。")
    assert report["mode"] == "reply" and report["accepted"]
    (request,) = verifier.requests
    payload = _review_payload(request)
    assert payload["original_request"]["text"] == verifier.run.message
    assert payload["response"] == verifier.output
    assert verifier.classify(report, mode="business")[1]["reply_completed"]
    assert not verifier.classify(report, runtime_status="failed")[1]["ok"]


def test_verifier_tells_model_to_merge_alternative_wording_into_one_reply_goal(verifier):
    report = _review_reply(
        verifier, "每句以A开头；若用中文，可改为每句以同一汉字开头并注明。",
        "以中文作答：以开头。",
    )
    assert report["accepted"]
    rules = _review_payload(verifier.requests[0])["rules"]
    assert any("替代" in rule for rule in rules)


def test_verifier_treats_code_answer_without_file_request_as_reply(verifier):
    report = _review_reply(
        verifier, "编写一个 Python 程序，读取某个目录下的所有文本文件，并返回出现次数最多的前 5 个单词。",
        "```python\nfrom collections import Counter\n```",
    )
    assert report["accepted"]
    rules = _review_payload(verifier.requests[0])["rules"]
    assert any("代码块本身就是交付" in rule for rule in rules)


def test_unmet_goal_is_named_in_verification_feedback(verifier):
    verifier.rows = []
    report = _verify_goals(verifier, goal("查询first", kind="reply", status="unmet", evidence_ids=[]))
    assert not report["accepted"]
    assert "first" in report["feedback"]


@pytest.mark.parametrize("use_frozen_id", [False, True])
def test_kind_downgrade_without_an_original_obligation_cannot_request_id_repair(
    verifier, use_frozen_id
):
    first = goal("查询first", kind="reply", evidence_ids=["response"])
    if use_frozen_id:
        first["goal_id"] = verifier.run.metadata["runtime_goal_contract"]["obligations"]["goals"][
            0
        ]["goal_id"]
    report = _verify_goals(verifier, first, goal("再查询second", evidence_ids=["child-second"]))
    assert not report["accepted"]
    assert "goal_obligation_kind_changed" in report["feedback"]
    assert len(verifier.requests) == 1


def test_blocked_goal_review_diagnostics_are_not_chat_copy(verifier):
    from app.application.agent_runtime.chat import runtime_chat_payload

    report = _verify_goals(
        verifier, goal(status="unmet", evidence_ids=[]), feedback="memory-private-test"
    )
    status, result = verifier.classify(report)
    assert status == "blocked"
    assert "memory-private-test" in result["verification_feedback"]
    result["failure_reason"] = result["verification_feedback"]
    public = runtime_chat_payload(result)
    assert public["data"]["error_code"] == "goal_verification_required"
    serialized = json.dumps(public, ensure_ascii=False)
    assert "memory-private-test" not in serialized and verifier.output not in serialized


def test_verifier_instructs_model_to_treat_text_requirements_as_reply_goals(verifier):
    verifier.run.message = "解释库存。每段以同一个字开头。"
    _freeze_goals(verifier, "reply", "解释库存", "每段以同一个字开头")
    verifier.output = "库：库存是当前持有的货物数量。\n\n库：入库会增加库存。"

    def evaluate_instructions(request):
        rules = _review_payload(request)["rules"]
        is_reply_constraint = any("仅约束回复正文" in rule for rule in rules)
        verifier.replies.append(
            response(
                review(
                    goal("解释库存", kind="reply", evidence_ids=["response"]),
                    goal(
                        "每段以同一个字开头",
                        goal_id="format",
                        kind="reply" if is_reply_constraint else "constraint",
                        evidence_ids=["response"],
                    ),
                )
            )
        )

    verifier.observe_request = evaluate_instructions
    assert verifier.verify()["accepted"]


@pytest.mark.parametrize("kind", [None, "reply", "constraint"])
def test_bound_business_objective_cannot_pass_without_receipt(verifier, kind):
    objective = "观察原订单状态"
    verifier.run.metadata["runtime_context"]["_runtime_goal_constraints"] = {
        "objective": objective,
        "entity_type": "sales_order",
        "entity_id": "original",
        "requires_approval": True,
    }
    verifier.run.metadata["runtime_goal_contract"] = build_goal_contract(verifier.run)
    verifier.rows = []
    assessments = [goal("查询first", kind="reply", evidence_ids=["response"])]
    verifier.freeze(
        {"source": "查询first", "kind": "read"},
        {"source": "再查询second", "kind": "read"},
        {"source_id": "objective", "source": objective, "kind": "read"},
    )
    if kind is not None:
        assessments.append(
            goal(
                objective,
                goal_id="bound-objective",
                kind=kind,
                source_id="objective",
                evidence_ids=["response"] if kind == "reply" else [],
            )
        )
    verifier.replies = [response(review(*assessments))]
    assert not verifier.verify()["accepted"]


def test_report_revalidation_rejects_tampered_verdict(verifier):
    report = _verify_goals(
        verifier,
        goal(),
        goal("再查询second", goal_id="second", status="unmet", evidence_ids=[]),
    )
    report["status"], report["accepted"] = "verified", True
    _refresh_digest(report)
    coverage = goal_report_coverage(
        verifier.run.metadata["runtime_goal_contract"], verifier.rows, verifier.output, [], report
    )
    assert not coverage["completed"]


@pytest.mark.parametrize(
    ("disposition", "feedback", "accepted"),
    [
        ("blocking", "业务结果未通过独立核验", False),
        ("blocking", "", False),
        ("advisory", "建议优化展示", True),
    ],
)
def test_non_attachment_review_veto_blocks_completion_and_delivery(
    verifier, disposition, feedback, accepted
):
    report = _verify_goals(
        verifier,
        goal(),
        goal("再查询second", goal_id="second"),
        feedback=feedback,
        feedback_disposition=disposition,
    )
    assert report["accepted"] is accepted
    assert verifier.classify(report)[0] == ("completed" if accepted else "blocked")
    if not accepted:
        assert report["status"] == "needs_work"
        assert (feedback or "独立核验未通过") in report["feedback"]

        # Previously accepted reports must not bypass the same delivery fence.
        report["status"], report["accepted"] = "verified", True
        _refresh_digest(report)
    coverage = goal_report_coverage(
        verifier.run.metadata["runtime_goal_contract"], verifier.rows, verifier.output, [], report
    )
    assert coverage["completed"] is accepted


def test_optional_reply_branches_are_one_goal_not_two_required_operations(verifier):
    report = _review_reply(verifier, "用英文解释库存；若用中文作答，可改为给出中文定义", "Inventory is the goods held by a business.")
    assert report["accepted"] and report["mode"] == "reply"
    payload = _review_payload(verifier.requests[0])
    assert any("二选一" in rule and "任一" in rule for rule in payload["rules"])


@pytest.mark.parametrize(
    "failure",
    [
        "receipt_missing",
        "late_success_after_timeout",
        "late_success_after_cancel",
        "contradictory_terminal",
        "state_missing",
    ],
)
def test_terminal_receipt_negative_controls_never_mark_completed(verifier, failure):
    from app.domain.task_lifecycle.agent_runtime_results import receipt_state, receipt_verified

    row = verifier.rows[0]
    if failure == "receipt_missing":
        row.pop("receipt")
    elif failure == "late_success_after_timeout":
        row["state"] = "timed_out"
    elif failure == "late_success_after_cancel":
        row["state"] = "cancelled"
    elif failure == "contradictory_terminal":
        row["receipt"]["status"] = "failed"
    else:
        row.pop("state")
    assert receipt_state(row) == "unknown"
    assert receipt_verified(row) is False

    # Even if another child is genuinely complete, the parent must preserve
    # the original uncertain side effect rather than resubmit either action.
    state, result = verifier.classify(None)
    assert state == "blocked"
    assert result["execution_state"] == "unknown"
    assert result["exit_status"] == "unknown"
    assert result["reconciliation_required"] is True
    assert result["needs_verification"] is True
    assert result["retryable"] is False
    assert result["business_completed"] is False
    assert result["verified_operations"] is False
    assert result["ok"] is False


def test_late_success_cannot_overwrite_an_older_unknown_execution_receipt(verifier):
    from app.domain.task_lifecycle.agent_runtime_results import receipt_state

    original = verifier.rows[0]
    original["state"] = "unknown"
    original["receipt"]["status"] = "completed"
    original["receipt"]["success"] = True
    original["receipt"]["verified"] = True
    assert receipt_state(original) == "unknown"
    assert verifier.classify(None)[0] == "blocked"


def _contract_checked_read_row():
    row = receipt("first")
    schema = {
        "type": "object",
        "required": ["success", "data"],
        "properties": {"success": {"type": "boolean"}, "data": {"type": "array"}},
    }
    check = {
        "check_id": "output_schema",
        "status": "passed",
        "source": "host_tool_contract",
        "evidence": {"schema_sha256": canonical_digest(schema), "business_fact_verified": False},
    }
    row.update(
        tool_id="employee",
        action="list",
        params={},
        fingerprint=canonical_digest({"tool_id": "employee", "action": "list", "params": {}}),
    )
    row["receipt"].update(
        verified=False,
        contract_checked=True,
        execution_receipt_verified=True,
        business_effect_verified=False,
        message="原执行回执已核验，业务目标尚未独立核验",
        verification={
            "protocol": "xcagi.result-verification.v1",
            "status": "not_required",
            "accepted": True,
            "steps": [{
                "status": "not_required",
                "accepted": True,
                "code": "read_only_output_contract_checked",
                "checks": [check],
            }],
        },
        tool_calls=[{
            "call_id": "call-emp-1",
            "step_id": "step-emp-1",
            "tool_id": "employee",
            "action": "list",
            "params": {},
            "status": "completed",
            "output": {
                "success": True,
                "message": "已发现 16 个员工",
                "data": [{"name": f"员工{i}"} for i in range(16)],
            },
        }],
    )
    return row


def test_contract_checked_read_receipt_proves_read_goal_without_verified_flag(verifier):
    verifier.run.message = "你看看现在我有多少员工"
    verifier.output = "你现在共有 16 个 AI 员工。"
    _freeze_goals(verifier, "read")
    verifier.rows = [_contract_checked_read_row()]
    seen = {}

    def observe(request):
        payload = _review_payload(request)
        seen.update(payload)
        assert len(payload["evidence"]) == 1

    verifier.observe_request = observe
    report = _verify_goals(
        verifier, goal("你看看现在我有多少员工", kind="read", evidence_ids=["child-first"])
    )
    item = seen["evidence"][0]
    assert item["read_complete"] is True
    assert item["receipt"]["verified"] is False
    assert len(item["receipt"]["tool_calls"][0]["output"]["data"]) == 16
    rules = "\n".join(seen["rules"])
    assert "只有 completed 且 success=true、verified=true 的宿主原任务回执能证明完成" not in rules
    assert report["status"] == "verified" and report["accepted"] is True, report["feedback"]
    coverage = goal_report_coverage(
        verifier.run.metadata["runtime_goal_contract"],
        verifier.rows,
        verifier.output,
        [],
        report,
        file_evidence=None,
    )
    assert coverage["completed"] is True, coverage
    status, result = verifier.classify(report)
    assert status == "completed" and result["output"] == verifier.output


def test_contract_checked_read_receipt_never_proves_write_goal(verifier):
    verifier.run.message = "给员工添加一条备注"
    verifier.output = "已添加备注。"
    _freeze_goals(verifier, "write")
    verifier.rows = [_contract_checked_read_row()]
    report = _verify_goals(
        verifier, goal("给员工添加一条备注", kind="write", evidence_ids=["child-first"])
    )
    assert report["accepted"] is False
    assert any("缺少独立核验的原任务回执" in err for err in report["feedback"].splitlines())
    assert verifier.classify(report)[0] != "completed"


def test_review_evidence_view_read_complete_rejects_write_failed_and_unbound_rows():
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.domain.task_lifecycle.agent_runtime_contract import goal_evidence_snapshot

    contract = build_goal_contract(AgentRun(user_id="71", message="查员工", run_id="p-read-flag"))
    checked = _contract_checked_read_row()
    write_row = receipt("second", read_only=False)
    failed = _contract_checked_read_row()
    failed.update(child_run_id="child-failed", child_task_id="task-failed")
    failed["receipt"].update(run_id="child-failed", task_id="task-failed")
    failed["state"], failed["receipt"]["status"] = "failed", "failed"
    failed["receipt"]["success"] = False
    unbound = copy.deepcopy(checked)
    unbound.update(child_run_id="child-unbound", child_task_id="task-unbound")
    unbound["receipt"].update(run_id="child-unbound", task_id="task-unbound")
    unbound["receipt"]["tool_calls"] = []

    rows = [checked, write_row, failed, unbound]
    snapshot = goal_evidence_snapshot(contract, rows, "16 个员工", [])
    view = _review_evidence_view(snapshot["evidence"])
    flags = {item["evidence_id"]: item["read_complete"] for item in view}
    assert flags == {
        "child-first": True,
        "child-second": False,
        "child-failed": False,
        "child-unbound": False,
    }


def _public_read(action, data, params):
    row = receipt(action)
    op = {"tool_id": "external_mcp", "action": action, "params": params}
    row.update(**op, fingerprint=canonical_digest(op))
    row["receipt"].update(
        child_updated_at="2026-11-22T10:00:04Z",
        tool_calls=[dict(**op, status="completed", call_id="c", step_id="s", output={"success": True, "data": data})],
    )
    return row


@pytest.mark.parametrize("defect", ["", "scope", "time", "source", "excerpt", "reply", "query", "missing",
                                    "file_ok", "file_reader", "file_argument", "file_reference"])
def test_read_evidence_bound_to_original_query_source_time_and_answer(verifier, defect):
    verifier.run.message = "查公开资料，读取原文说明重试次数。"
    verifier.output = "原文规定最多重试三次。"
    _freeze_goals(verifier, "read")
    source = "https://docs.example.org/policy"
    params = {"documentation": "https://docs.example.org/guide", "endpoint": "https://docs.example.org/mcp",
                  "tool": "search", "query": "retry count"}
    data = dict(**params, arguments={"keywords": "retry count"}, defaults={}, query_field="keywords",
                read_id="task-read", retrieved_at="2026-11-22T10:00:01Z", contract="digest",
                content="Policy reference", sources=[{"url": source}], source="anonymous_mcp")
    page = dict(data, url=source, source="public_document", read_at=data["retrieved_at"],
                retrieved_at="2026-11-22T10:00:03Z", content="Limit: three retries.")
    if defect == "scope":
        page["endpoint"] = "https://other.example.org/mcp"
    if defect == "time":
        page["retrieved_at"] = "2026-11-21T10:00:01Z"
    if defect == "source":
        data["sources"] = []
    if defect == "query":
        data["arguments"] = page["arguments"] = {"keywords": "test"}
    ref = {"url": source, "read_id": "task-read"}
    if defect.startswith("file_"):
        data["reader"] = {"name": "read_docs", "document_field": "file", "contract": "a" * 64}
        data["sources"] = [{"file": "other.html" if defect == "file_reference" else "policy.html"}]
        page.pop("url")
        ref = {"file": "policy.html", "read_id": "task-read"}
        page.update(file=ref["file"], reader={} if defect == "file_reader" else data["reader"],
                    document_arguments={"file": "other.html" if defect == "file_argument" else ref["file"]})
    verifier.rows = [_public_read("read", data, params), _public_read("document", page, ref)]
    defect = "" if defect == "file_ok" else defect
    g = goal(verifier.run.message, evidence_ids=["child-document"])
    if defect != "missing":
        g["read_citations"] = [{
            "evidence_id": "child-document", "source_excerpt": "two" if defect == "excerpt" else "three retries",
            "response_excerpt": "重试两次" if defect == "reply" else "重试三次",
        }]
    attempts = 2 if defect in ("excerpt", "reply", "missing") else 1
    verifier.replies = [response(review(g)) for _ in range(attempts)]
    report = verifier.verify()
    assert len(verifier.requests) == attempts
    assert report["accepted"] is (not defect), report
    assert goal_report_coverage(verifier.run.metadata["runtime_goal_contract"], verifier.rows,
                                verifier.output, [], report)["completed"] is (not defect)


def test_declined_read_can_replan_without_erasing_failures_or_granting_writes(verifier):
    from app.domain.task_lifecycle.runtime_read_failures import recovered_read_candidate

    denied = _public_read("probe", {}, {"documentation": "https://docs.example.org/guide"})
    denied["state"] = "blocked"
    denied["receipt"].update(status="blocked", success=False, verified=False,
                             verification={"accepted": False, "status": "failed"})
    call = denied["receipt"]["tool_calls"][0]
    call.update(status="failed", output={"success": False, "execution_status": "not_started"})
    success = receipt()
    assert recovered_read_candidate([denied, success])
    verifier.run.metadata.update(runtime_completion_basis="receipts", runtime_completion_mode="auto")
    _freeze_goals(verifier, "read")
    verifier.rows = [denied, success]
    report = _verify_goals(verifier, goal(verifier.run.message, evidence_ids=["child-first"]))
    assert report["accepted"], report
    assert goal_report_coverage(verifier.run.metadata["runtime_goal_contract"], verifier.rows,
                                verifier.output, [], report)["completed"]
    assert denied["state"] == "blocked" and not recovered_read_candidate([success, denied])
    for change in ({"read_only": False}, {"state": "unknown"}, {"child_run_id": "unbound"}):
        assert not recovered_read_candidate([{**denied, **change}, success])
    call["output"]["outcome"] = "unknown"
    assert not recovered_read_candidate([denied, success])


@pytest.mark.parametrize("variant", ["past", "foreign", "new_action"])
def test_previous_observation_supports_only_the_bound_historical_reply(verifier, variant):
    from app.domain.task_lifecycle.runtime_receipts import read_goal_requires_review

    verifier.run.message = "上次实际查到什么？"
    verifier.output = "上次查到三次。"
    verifier.run.metadata.update(runtime_completion_basis="receipts", runtime_completion_mode="auto",
        _xiaox_input_data={"previous_task": {"source_run_id": "previous", "verified_steps": [
            {"tool_id": "external_mcp", "action": "read", "child_run_id": "past", "content": "three retries",
             "observed_at": "2026-11-22T10:00:04Z"}]}})
    kind = "read" if variant == "new_action" else "reply"
    _freeze_goals(verifier, kind)
    assert read_goal_requires_review(verifier.run.metadata["runtime_goal_contract"], [], verifier.output)
    g = goal(verifier.run.message, kind=kind, evidence_ids=["past" if kind == "read" else "response"])
    g["read_citations"] = [{"evidence_id": "foreign" if variant == "foreign" else "past",
                            "source_excerpt": "three retries", "response_excerpt": "三次"}]
    report = _verify_goals(verifier, g)
    assert report["accepted"] is (variant == "past"), report


def test_settled_read_receipts_deliver_despite_unavailable_goal_report():
    from types import SimpleNamespace

    from app.domain.task_lifecycle.agent_runtime_contract import goal_evidence_snapshot
    from app.domain.task_lifecycle.runtime_receipts import (
        read_goal_requires_review,
        receipt_read_complete,
    )

    run = SimpleNamespace(
        user_id="71",
        message="viewer 角色关联了多少个权限？请查真实数据库，不要猜。",
        run_id="p-read-settled",
        metadata={"runtime_completion_basis": "receipts", "runtime_completion_mode": "auto"},
    )
    full_contract = build_goal_contract(run)
    assert full_contract["scope"]["completion_basis"] == "receipts"
    checked = _contract_checked_read_row()
    assert checked.get("read_only") is True
    rows = [checked]
    assert receipt_read_complete(checked, peers=rows) is True

    output = "查了真实数据库：viewer 角色在 role_permissions 表中共关联 6 个权限。"
    assert read_goal_requires_review(full_contract, rows, output, None) is False

    snap = goal_evidence_snapshot(full_contract, rows, output, None)
    failed_report = {
        "protocol": full_contract["protocol"],
        "goal_digest": full_contract["digest"],
        "evidence_digest": snap["digest"],
        "response_digest": snap["response_digest"],
        "digest": "",
        "status": "unavailable",
        "accepted": False,
        "error_code": "goal_verification_invalid_gap",
    }
    failed_report["report_digest"] = canonical_digest(
        {k: v for k, v in failed_report.items() if k != "report_digest"}
    )
    cov = goal_report_coverage(full_contract, rows, output, None, failed_report)
    assert cov["completed"] is True, cov
