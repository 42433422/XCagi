"""Immutable original goals, host scope and independent result evidence."""

from __future__ import annotations

import copy
import re
from typing import Any

from xcagi_core import (
    WORKBOOK_WRITER,
    goal_source_spans,
    goal_span_errors,
    review_manifest_match,
    review_tally,
)

from app.domain.task_lifecycle import goal_review_models as models
from app.domain.task_lifecycle.goal_file_evidence import _verified_evidence, runtime_file_evidence
from app.domain.task_lifecycle.goal_review_models import (
    GOAL_REVIEW_BATCH_SIZE,
    MAX_GOAL_REVIEW_ITEMS,
    goal_review_spans,
    obligation_review_errors,
    review_obligations,
    reviews_at_delivery,
    validate_inventory_contract,
)
from app.domain.task_lifecycle.results import (
    goal_receipt_evidence,
    verified_document_navigation,
)
from app.utils.path_io.json_records import canonical_digest as canonical_digest

# Public model aliases retained for existing contract consumers.
REPAIRABLE_GOAL_REVIEW_ERRORS = models.REPAIRABLE_GOAL_REVIEW_ERRORS
FileCitation = models.FileCitation
GoalAssessment = models.GoalAssessment
GoalReview = models.GoalReview
PlannedNavigation = models.PlannedNavigation
PlannedToolCall = models.PlannedToolCall
PlanToolAction = models.PlanToolAction
goal_source_catalogue = models.goal_source_catalogue
plan_navigation_entries = models.plan_navigation_entries
review_schema = models.review_schema


class AgentRuntimeContractError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


GOAL_PROTOCOL = "xcmax.agent-goal.v2"
_SCOPE_FIELDS = (
    "user_id", "actor_id", "tenant_id", "mod_id", "active_mod_id", "employee_id",
    "session_id", "conversation_id", "workspace_id", "parent_run_id", "parent_task_id",
    "root_run_id", "employee_tool_allowlist", "_employee_gate_contract",
)


def goal_scope(run: Any) -> dict[str, Any]:
    """Bind host identity and restrictions without copying authentication secrets."""
    metadata = run.metadata
    context = metadata.get("runtime_context") or {}
    scope = {
        "run_id": run.run_id,
        "owner_id": run.user_id,
        "allowed_actions": copy.deepcopy(metadata.get("runtime_allowed_actions")),
        "entity_binding_digest": canonical_digest(context.get("enterprise_cognition")),
        **{key: copy.deepcopy(context.get(key)) for key in _SCOPE_FIELDS},
    }
    if "_employee_event_binding" in context:
        scope["_employee_event_binding"] = copy.deepcopy(context["_employee_event_binding"])
    scope["constraints"] = copy.deepcopy(context.get("_runtime_goal_constraints") or {})
    if metadata.get("runtime_completion_basis") == "receipts":
        scope.update(completion_basis="receipts", completion_mode=metadata["runtime_completion_mode"])
    if metadata.get("runtime_requested_deliverable") == "action_plan":
        scope["requested_deliverable"] = "action_plan"
        if metadata.get("plan_delivery_version") == 1:
            scope["plan_delivery_version"] = 1
    return scope


def build_goal_contract(
    run: Any,
    *,
    history: list[dict[str, Any]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    context_evidence: list[dict[str, Any]] | None = None,
    obligations: dict[str, Any] | None = None,
    review_at_delivery: bool = False,
) -> dict[str, Any]:
    """Persist the user's request; this contract neither plans nor authorizes actions."""
    if not isinstance(run.message, str) or not run.message.strip():
        raise AgentRuntimeContractError("invalid_goal", "原始任务不能为空")
    historical = history if history is not None else run.metadata.get("_xiaox_history")
    request = {
        "text": run.message,
        "input_data": copy.deepcopy(run.metadata.get("_xiaox_input_data")),
        "attachments": copy.deepcopy(attachments or []),
        "context_evidence": copy.deepcopy(context_evidence or []),
        "history": [
            {"role": row["role"], "content": row["content"]}
            for row in historical or []
            if isinstance(row, dict)
            and row.get("role") in {"user", "assistant", "tool"}
            and isinstance(row.get("content"), str)
        ],
    }
    if review_at_delivery:
        request["review_at_delivery"] = True
    contract = {"protocol": GOAL_PROTOCOL, "scope": goal_scope(run), "request": request}
    if obligations is not None:
        contract["obligations"] = copy.deepcopy(obligations)
    try:
        validate_inventory_contract(contract)
        return {**contract, "digest": canonical_digest(contract)}
    except (TypeError, ValueError) as exc:
        raise AgentRuntimeContractError("invalid_goal", "原始任务数据不能持久化") from exc


def validate_goal_contract(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or set(value) - {"obligations"} != {"protocol", "scope", "request", "digest"}
        or value.get("protocol") != GOAL_PROTOCOL
        or not isinstance(value.get("scope"), dict)
        or not isinstance(value.get("request"), dict)
        or not isinstance(value["request"].get("text"), str)
        or not value["request"]["text"].strip()
        or value.get("digest")
        != canonical_digest({key: item for key, item in value.items() if key != "digest"})
    ):
        raise AgentRuntimeContractError("goal_changed", "原始目标合同无效或已改变")
    try:
        validate_inventory_contract(value)
    except (ValueError, TypeError, KeyError) as exc:
        raise AgentRuntimeContractError("goal_changed", "原始义务清单无效或已改变") from exc
    return copy.deepcopy(value)


def validate_runtime_goal(run: Any) -> str:
    """Recheck immutable request and scope for each grant, tool and final decision."""
    contract = validate_goal_contract(run.metadata.get("runtime_goal_contract"))
    # 冻结合同已保存原始历史；重启后的暂存任务可能尚无运行期历史副本，
    # 此时以合同内的同一份历史重建，避免把“未重建”误判为原目标改变。
    history = contract["request"].get("history") if run.metadata.get("_xiaox_history") is None else None
    if contract != build_goal_contract(
        run,
        history=history,
        attachments=contract["request"].get("attachments"),
        context_evidence=contract["request"].get("context_evidence"),
        obligations=contract.get("obligations"),
        review_at_delivery=reviews_at_delivery(contract),
    ):
        raise AgentRuntimeContractError("goal_changed", "原任务、历史或授权范围已改变")
    return str(contract["digest"])


def goal_answers(run: Any) -> list[dict[str, Any]]:
    """Only host-persisted answers extend the original request, never model history."""
    return [
        {
            "source_id": f"answer:{event.event_id}",
            "question": event.data.get("question"),
            "answer": event.data.get("answer"),
            "input_data": copy.deepcopy(event.data.get("input_data")),
        }
        for event in run.events
        if event.event_type == "runtime.input_answered"
    ]


def goal_evidence_snapshot(
    contract: dict[str, Any],
    rows: list[dict[str, Any]],
    output: str,
    answers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deduplicate aliases while binding complete receipts, including failed attempts."""
    from app.domain.task_lifecycle.execution_migration import no_effect_repair_sources

    contract = validate_goal_contract(contract)
    repaired = no_effect_repair_sources(rows)
    evidence: dict[str, dict[str, Any]] = {}
    tasks: dict[str, str] = {}
    effects: dict[str, str] = {}
    conflicts = []
    for row in rows:
        child = str(row.get("child_run_id") or "")
        task = str(row.get("child_task_id") or "")
        operation, receipt, has_receipt = goal_receipt_evidence(row)
        fingerprint = canonical_digest(operation)
        item = {
            "evidence_id": child,
            "task_id": task,
            **operation,
            "fingerprint": fingerprint,
            "read_only": row.get("read_only") is True,
            "state": row.get("state"),
            "created_at": row.get("created_at"),
            "receipt": receipt,
        }
        if child in repaired or row.get("repair_source_node_ids"):
            item["goal_node_id"] = row.get("goal_node_id")
            item["repair_source_node_ids"] = row.get("repair_source_node_ids", [])
        from app.domain.office_draft import draft_action

        if draft_action(row):
            item["published_draft"] = True
        tracks_effect = not item["read_only"] and child not in repaired
        if (
            not child
            or not task
            or not has_receipt
            or row.get("fingerprint") != fingerprint
            or receipt.get("run_id") != child
            or receipt.get("task_id") != task
            or tasks.get(task, child) != child
            or (child in evidence and evidence[child] != item)
            or (tracks_effect and fingerprint in effects and effects[fingerprint] != child)
        ):
            conflicts.append(child or task or "missing_child_identity")
        else:
            evidence[child], tasks[task] = item, child
            if tracks_effect:
                effects[fingerprint] = child
    snapshot = {
        "goal_digest": contract["digest"],
        "answers": copy.deepcopy(answers or []),
        "evidence": [evidence[key] for key in sorted(evidence)],
        "conflicts": sorted(set(conflicts)),
        "response_digest": canonical_digest(output),
    }
    return {**snapshot, "digest": canonical_digest(snapshot)}


_FUTURE_SCOPE_RE = re.compile(
    r"(?:接下来|后续|以后|之后|未来)(?:的)?(?:所有|全部|每一|每次|每个)?(?:对话|回复|回答|轮次|回合)"
)
_REPLY_STYLE_RE = re.compile(r"语气|口吻|风格|说话方式|措辞|称呼")
_STYLE_NEGATION_RE = re.compile(r"不要|不得|禁止|请勿|勿再|停止|取消|别再")


def is_deferred_reply_preference(request_text: str, goal: GoalAssessment) -> bool:
    """Host-only: a future-turn tone preference cannot be proven by this turn's reply."""
    if goal.kind != "constraint" or goal.status != "not_applicable" or goal.evidence_ids:
        return False
    source = goal.source
    if source not in request_text or not source.strip():
        return False
    # 引用、转述或被括起来的要求不是在要求本轮执行。
    start = request_text.index(source)
    before = request_text[start - 1] if start else ""
    after = request_text[start + len(source)] if start + len(source) < len(request_text) else ""
    if (before and before in "“”\"'「」『』（(") or (after and after in "“”\"'「」『』）)"):
        return False
    if not (_FUTURE_SCOPE_RE.search(source) and _REPLY_STYLE_RE.search(source)):
        return False
    return not _STYLE_NEGATION_RE.search(source)


def _batch_goal_capacity(row: dict[str, Any]) -> int:
    """Bound a workbook batch by independently checked changes, not plan grouping."""
    params = row.get("params")
    if (row.get("tool_id"), row.get("action")) != ("employee", "execute") or not isinstance(
        params, dict
    ):
        return 1
    if params.get("employee_id") != WORKBOOK_WRITER:
        return 1
    for step in row["receipt"].get("verification", {}).get("steps") or []:
        for check in step.get("checks") or []:
            evidence = check.get("evidence") or {}
            changes = evidence.get("cell_changes") or {}
            if (
                check.get("source") == "workbook_qc"
                and check.get("status") == "passed"
                and evidence.get("sections", {}).get("conformance") == "pass"
                and changes.get("scan_complete") is True
            ):
                count = 0
                for group in changes.get("groups") or []:
                    amount = group.get("count") if isinstance(group, dict) else None
                    if type(amount) is int:
                        count += amount
                return min(64, max(1, count))
    return 1


def planned_tool_calls(review: dict[str, Any]) -> list[dict[str, Any]]:
    return [call for goal in review["goals"] for call in goal.get("planned_calls", [])]


def _plan_proofs_match(review: dict[str, Any], proofs: Any) -> bool:
    calls = planned_tool_calls(review)
    return (
        isinstance(proofs, list)
        and len(calls) == len(proofs)
        and all(
            isinstance(proof, dict)
            and proof.get("call_digest") == canonical_digest(call)
            and isinstance(proof.get("schema_digest"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", proof["schema_digest"]))
            for call, proof in zip(calls, proofs, strict=True)
        )
    )


def _navigation_path_matches(entry: dict[str, Any], excerpt: str) -> bool:
    for label in (*entry["breadcrumb"], entry["label"]):
        _, matched, excerpt = excerpt.partition(label)
        if not matched:
            return False
    return True


def _quotes_planned_action(call: PlannedToolCall, output: str) -> bool:
    excerpt = call.response_excerpt
    if excerpt not in output:
        return False
    identity = re.escape(f"{call.tool_id}.{call.action}")
    reference = re.compile(rf"(?<![\w.]){identity}(?!\w|\.\w)", re.ASCII)
    if reference.search(excerpt):
        return bool(reference.search(output))
    # The public MCP adapter also represents a business operation as two named
    # arguments. Require a single unambiguous pair in the quoted invocation.
    if not re.search(r"(?<![\w.])(?:mcp__xcmax__)?execute_action(?![\w.])", excerpt, re.ASCII):
        return False
    fields = re.findall(
        r"""(?<![\w.])["']?(tool_id|action)["']?\s*[:=]\s*["']?([\w.-]+)""", excerpt, re.ASCII
    )
    return sorted(fields) == [("action", call.action), ("tool_id", call.tool_id)] and bool(
        re.search(rf"(?<![\w.-]){re.escape(excerpt)}(?![\w.-])", output, re.ASCII)
    )


def _proved_objective(goal: GoalAssessment, verified: dict) -> bool:
    receipts = set(goal.evidence_ids) - {"response"}
    return goal.status == "satisfied" and bool(receipts) and receipts <= verified.keys()


def validate_goal_review(
    raw: Any,
    contract: dict[str, Any],
    snapshot: dict[str, Any],
    output: str,
    *,
    file_evidence: dict[str, dict[str, Any]] | None = None,
    require_completion: bool = True,
    source_batch: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """A model can associate facts with goals; it cannot mint execution evidence."""
    review = GoalReview.model_validate(raw)
    sources = goal_source_catalogue(contract, snapshot["answers"])
    constraints = contract["scope"].get("constraints") or {}
    # History can ground a retained term in today's reply, never serve as
    # the current objective or authorize a tool action.
    current_reply = any(
        (goal.source_id == "request" or goal.source_id.startswith("answer:"))
        and goal.source_id in sources
        and goal.kind == "reply"
        and (
            (goal.status == "satisfied" and goal.evidence_ids == ["response"])
            or (goal.status == "unmet" and goal.evidence_ids in ([], ["response"]))
        )
        and goal.source in sources[goal.source_id]["text"]
        for goal in review.goals
    )
    prior_requests = [source["text"] for key, source in sources.items() if key.startswith("history:")]
    evidence = {row["evidence_id"]: row for row in snapshot["evidence"]}
    verified = _verified_evidence(snapshot)
    # A directory/query adapter may have a genuine host output-contract
    # check without proving a business mutation. Reuse the same bound read
    # contract as the original direct-read gate, only for read obligations.
    # Never let this weaker proof stand in for a write/receipt confirmation,
    # a bound operational objective, or independently verified artifact.
    from app.domain.task_lifecycle.runtime_receipts import receipt_read_complete

    read_rows = [
        dict(row, child_run_id=row["evidence_id"], child_task_id=row["task_id"])
        for row in evidence.values()
    ]
    read_evidence = {
        row["child_run_id"]: evidence[row["child_run_id"]]
        for row in read_rows
        if row.get("read_only") is True
        and isinstance(row["receipt"].get("tool_calls"), list)
        and any(
            isinstance(call, dict)
            and call.get("status") == "completed"
            and call.get("call_id") and call.get("step_id")
            and all(call.get(field) == row.get(field) for field in ("tool_id", "action", "params"))
            for call in row["receipt"]["tool_calls"]
        )
        and receipt_read_complete(row, peers=read_rows)
    }
    attempts: set[str] = set()
    if contract["scope"].get("completion_basis") == "receipts" and verified.keys() != evidence.keys():
        from app.domain.task_lifecycle.runtime_read_failures import terminal_read_failure

        failed = [dict(row, child_run_id=k, child_task_id=row["task_id"]) for k, row in evidence.items() if k not in verified]
        if any(g.kind == "write" and g.status == "satisfied" for g in review.goals) and all(
            row["state"] == "failed" for row in failed
        ) and terminal_read_failure(failed):
            attempts = evidence.keys() - verified.keys()
    if file_evidence is None:
        file_evidence = runtime_file_evidence(contract, snapshot)
    errors = list(snapshot["conflicts"]) + obligation_review_errors(
        contract,
        review.goals,
        snapshot["answers"],
        require_completion=require_completion,
        source_batch=source_batch,
    )
    spans = goal_source_spans(sources, MAX_GOAL_REVIEW_ITEMS)
    if reviews_at_delivery(contract) or source_batch is not None or len(spans) > GOAL_REVIEW_BATCH_SIZE:
        expected = {s["span_id"]: (s["source_id"], s["text"]) for s in source_batch or spans}
        errors.extend(goal_span_errors(expected, review.goals))
    if file_evidence is not None and review.feedback_disposition is None:
        errors.append("附件核验缺少反馈结论")
    # A reviewer veto is a completion fence for every goal, not only attachments.
    # Retain valid provenance for compensation and batch-checkpoint recovery.
    if require_completion and review.feedback_disposition == "blocking":
        errors.append(
            review.feedback
            or ("附件事实未通过核验" if file_evidence is not None else "独立核验未通过")
        )
    seen: set[str] = set()
    assigned: dict[str, list[str]] = {}
    deferred_preferences = 0
    planned_delivery = contract["scope"].get("requested_deliverable") == "action_plan"
    navigation = {entry["id"]: entry for entry in plan_navigation_entries(contract)}
    for goal in review.goals:
        if (goal.kind == "planned_action" and not planned_delivery) or (
            goal.kind in {"read", "write"} and planned_delivery
        ):
            errors.append(f"目标 {goal.goal_id} 与原任务的交付类型不符")
        has_plan_evidence = bool(goal.planned_calls or goal.planned_navigation)
        if has_plan_evidence and goal.kind != "planned_action":
            errors.append(f"目标 {goal.goal_id} 的动作或入口需要按方案核对")
        if goal.kind == "planned_action" and goal.status == "satisfied" and not has_plan_evidence:
            errors.append(
                f"方案目标 {goal.goal_id} 缺少可核对的业务动作或人工入口。请按当前账号能力及导航目录给出方案。"
            )
        for citation in goal.planned_navigation:
            entry = navigation.get(citation.navigation_id)
            if (
                entry is None
                or citation.response_excerpt not in output
                or not _navigation_path_matches(entry, citation.response_excerpt)
            ):
                errors.append(f"方案入口 {citation.navigation_id} 与当前导航或成稿原文不一致")
        for call in goal.planned_calls:
            if not _quotes_planned_action(call, output):
                errors.append(f"方案动作 {call.tool_id}.{call.action} 未见于当前成稿")
        source = sources.get(goal.source_id)
        source_known = source is not None
        source_matches = source is not None and goal.source in source["text"]
        # Persisted v2 reports used a user-history alias. New reports receive
        # granular IDs; compatibility must not promote assistant/tool text.
        if goal.source_id == "history":
            source_known = bool(prior_requests)
            source_matches = any(goal.source in text for text in prior_requests)
        if goal.goal_id in seen:
            errors.append(f"goal_id_duplicate: 目标 {goal.goal_id} 的唯一标识重复")
        if not source_known:
            errors.append(
                f"goal_source_unknown: 目标 {goal.goal_id} 的来源 {goal.source_id} 不存在，缺少原始请求证据"
            )
        elif not source_matches:
            errors.append(
                f"goal_source_mismatch: 目标 {goal.goal_id} 的引用不匹配来源 {goal.source_id}，缺少原始请求证据"
            )
        if source is not None and goal.kind not in source["allowed_kinds"]:
            errors.append(f"goal_source_kind_invalid: 目标 {goal.goal_id} 超出来源允许的交付类型")
        if (goal.source_id == "history" or goal.source_id.startswith("history:")) and not (
            current_reply
            and goal.kind in {"reply", "constraint"}
            and (goal.kind == "reply" or goal.evidence_ids == ["response"])
            and (
                (goal.status == "satisfied" and goal.evidence_ids == ["response"])
                or (goal.status == "unmet" and goal.evidence_ids in ([], ["response"]))
            )
        ):
            errors.append(
                f"goal_history_scope_invalid: 目标 {goal.goal_id} 的历史来源仅能补充本轮回复条件，不能授权业务动作"
            )
        seen.add(goal.goal_id)
        if file_evidence is not None and goal.kind in {"read", "reply"} and goal.file_basis is None:
            errors.append(f"目标 {goal.goal_id} 未区分附件事实与独立回复")
        if goal.file_basis in {"passages", "complete"}:
            if goal.status != "unmet" and (
                goal.status != "satisfied"
                or not goal.file_citations
                or not file_evidence
                or any(
                    citation.evidence_id not in file_evidence
                    or citation.response_excerpt not in output
                    or citation.source_excerpt not in file_evidence[citation.evidence_id]["text"]
                    or (
                        goal.file_basis == "complete"
                        and file_evidence[citation.evidence_id]["coverage"]["truncated"]
                    )
                    for citation in goal.file_citations
                )
            ):
                errors.append(
                    f"目标 {goal.goal_id} 缺少可核对的文件内容或所需完整范围，不能确认附件事实"
                )
        elif goal.file_citations:
            errors.append(f"目标 {goal.goal_id} 的文件引文缺少来源类型")
        selected = set(goal.evidence_ids)
        if len(selected) != len(goal.evidence_ids) or selected - evidence.keys() - {"response"}:
            errors.append(f"目标 {goal.goal_id} 引用了不存在的回执")
        if is_deferred_reply_preference(contract["request"]["text"], goal):
            # 跨轮回复偏好由宿主依据原文识别，本轮只记录待观察，不算已核验。
            deferred_preferences += 1
            continue
        if goal.status == "unmet":
            if require_completion:
                errors.append(f"目标 {goal.goal_id} 尚未完成：{goal.source[:160]}")
            continue
        # 只引用正文的约束只能约束回复本身，按正文目标核对，不要求业务回执。
        if goal.kind in {"reply", "planned_action"} or (
            goal.kind == "constraint" and selected == {"response"}
        ):
            if goal.status != "satisfied" or selected != {"response"} or not output.strip():
                errors.append(f"回复目标 {goal.goal_id} 没有完整正文")
        elif goal.kind in {"read", "write"}:
            # An original contract-checked read can support an explicit
            # read obligation after independent semantic review. Write
            # obligations still require independently verified effects.
            receipts = selected - {"response"}
            admissible = {**verified, **read_evidence} if goal.kind == "read" else verified
            if not receipts or not receipts <= admissible.keys():
                errors.append(f"业务目标 {goal.goal_id} 缺少独立核验的原任务回执")
            if goal.status == "not_applicable":
                if not receipts or any(
                    not admissible.get(key, {}).get("read_only") for key in receipts
                ):
                    errors.append(f"条件目标 {goal.goal_id} 未提供只读前提证据")
            elif goal.kind == "write":
                writes = {
                    key for key in receipts if not verified.get(key, {}).get("read_only", True)
                }
                if not writes:
                    errors.append(f"写入目标 {goal.goal_id} 不能用只读结果冒充完成")
                for key in writes:
                    owners = assigned.setdefault(key, [])
                    if not owners or len(owners) < _batch_goal_capacity(verified[key]):
                        owners.append(goal.goal_id)
                    else:
                        errors.append(f"目标 {goal.goal_id} 重用了 {owners[0]} 的同一写入回执")
            elif any(not admissible.get(key, {}).get("read_only", True) for key in receipts):
                errors.append(f"只读目标 {goal.goal_id} 包含额外写入")
        elif goal.status != "satisfied" or (selected - {"response"}) - verified.keys() - attempts:
            errors.append(f"约束 {goal.goal_id} 的核验无效")
    if deferred_preferences and not any(
        goal.kind == "reply"
        and goal.status == "satisfied"
        and set(goal.evidence_ids) == {"response"}
        for goal in review.goals
    ):
        # 跨轮偏好不能替代本轮实际交付。
        errors.append("跨轮回复偏好未附带本轮已核验的回复目标")
    successful_writes = {
        key
        for key, row in evidence.items()
        if not row["read_only"] and not row.get("published_draft") and row["receipt"].get("success") is True
    }
    if source_batch is None and successful_writes - assigned.keys():
        errors.append("存在未被原始目标覆盖的写入回执")
    bound = constraints.get("objective")
    if bound and (
        source_batch is None or any(row["source_id"] == "objective" for row in source_batch)
    ):
        bound_goals = [goal for goal in review.goals if goal.source_id == "objective"]
        if not bound_goals:
            errors.append("未核对宿主绑定的经营目标")
        elif any(
            goal.kind not in {"read", "write"}
            or ((require_completion or goal.status != "unmet") and not _proved_objective(goal, verified))
            for goal in bound_goals
        ):
            # 宿主已结构化的经营义务不能用回复或空证据降级为完成。
            errors.append("宿主绑定的经营目标必须由独立核验的业务回执证明")
    return review.model_dump(), errors


def valid_compensation_review(
    raw: Any,
    contract: dict[str, Any],
    snapshot: dict[str, Any],
    output: str,
    *,
    file_evidence: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """Allow incomplete outcomes only with valid provenance, never new authority."""
    try:
        review, errors = validate_goal_review(
            raw, contract, snapshot, output, file_evidence=file_evidence, require_completion=False
        )
        if errors:
            return False
        if file_evidence is None:
            file_evidence = runtime_file_evidence(contract, snapshot)
        # An unmet file goal may lack a citation or complete input. Any citation
        # it does supply must still refer to the real current source and output.
        for goal in review["goals"]:
            if goal["status"] != "unmet":
                continue
            for citation in goal["file_citations"]:
                source = (file_evidence or {}).get(citation["evidence_id"])
                if (
                    source is None
                    or citation["source_excerpt"] not in source["text"]
                    or citation["response_excerpt"] not in output
                ):
                    return False
    except (TypeError, ValueError, KeyError):
        return False
    return True


def _missing_attachment_evidence(contract: dict, snapshot: dict) -> bool:
    """An earlier conversation or a different file cannot certify an OCR preview."""
    required = []
    for item in contract["request"].get("attachments") or ():
        if not isinstance(item, dict):
            return True
        if item.get("source") != "owned_elt_upload":
            continue
        preview, metadata = item.get("preview"), item.get("metadata")
        if not isinstance(preview, dict) or not isinstance(metadata, dict):
            return True
        coverage = preview.get("coverage")
        if not isinstance(coverage, dict):
            return True
        if coverage.get("method") == "ocr_unverified":
            required.append((metadata.get("upload_id"), metadata.get("sha256")))
    if not required:
        return False
    sources = runtime_file_evidence(contract, snapshot) or {}
    return any(
        not isinstance(key, str) or key not in sources or sources[key]["sha256"] != digest
        for key, digest in required
    )


def review_result(review, errors):
    issues = errors + review["violations"] + review["uncovered_sources"]
    mode, verified, delivered = review_tally(
        [
            (g["kind"], g["status"], g["file_basis"], bool(g["planned_calls"] or g["planned_navigation"]))
            for g in review["goals"]
        ],
        not issues,
    )
    return mode, verified, delivered, issues


def goal_report_coverage(
    contract: Any,
    rows: list[dict[str, Any]],
    output: str,
    answers: list[dict[str, Any]] | None,
    report: Any,
    *,
    file_evidence: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Re-evaluate a persisted report against the exact current host evidence."""
    result = {"completed": False, "required": 0, "verified": 0, "mode": "business", "errors": []}
    try:
        snapshot = goal_evidence_snapshot(contract, rows, output, answers)
        if (
            not isinstance(report, dict)
            or report.get("protocol") != GOAL_PROTOCOL
            or report.get("goal_digest") != contract["digest"]
            or report.get("evidence_digest") != snapshot["digest"]
            or report.get("response_digest") != snapshot["response_digest"]
            or report.get("report_digest")
            != canonical_digest(
                {key: value for key, value in report.items() if key != "report_digest"}
            )
        ):
            result["errors"] = ["目标、补答、执行回执或回复已改变，需要重新核验"]
            return result
        from app.domain.task_lifecycle.runtime_read_failures import recovered_read_candidate

        direct = contract["scope"].get("completion_basis") == "receipts"
        if direct:
            from app.domain.task_lifecycle.runtime_receipts import (
                ordered_reply,
                read_goal_requires_review,
                receipt_read_complete,
                verified_receipt_artifacts,
            )

            business = bool(rows) or contract["scope"]["completion_mode"] == "business"
            verified = sum(receipt_read_complete(row, peers=rows) for row in rows)
            result.update(basis="receipts", mode="business" if business else "reply",
                          required=len(rows), verified=verified)
            if not business and _missing_attachment_evidence(contract, snapshot):
                return {
                    **result, "required": 1, "error_code": "attachment_evidence_missing",
                    "errors": ["图片识别文字尚未核实，请上传可读取的原文件或补充原文。"],
                }
            if snapshot["conflicts"]:
                return result
            # A read can deliver a verified file or navigation. An empty data
            # reply cannot be replaced by the number of successful tool calls.
            if (
                rows and not output.strip()
                and all(row.get("read_only") is True and not verified_document_navigation(row) for row in rows)
                and not verified_receipt_artifacts(rows)
            ):
                return {**result, "error_code": "empty_reply", "errors": ["查询已执行，未返回可交付的答复。"]}
            if ordered_reply(contract, rows, output, answers) == "":
                return {**result, "error_code": "read_answer_mismatch",
                        "errors": ["答复与原清单、已核验档案或补充要求不一致，未发送资料。"]}
            semantic_read = read_goal_requires_review(contract, rows, output, answers or ())
            if verified == len(rows) and not semantic_read:
                result["completed"] = report.get("status") == "not_required" and (bool(rows) if business else bool(output.strip()))
                return result
            if not semantic_read and (
                not output.strip() or not recovered_read_candidate(rows)
                or not (report.get("review") or report.get("error_code"))
            ):
                return result
            result["basis"] = "goal_review"
            if not report.get("review"):
                if semantic_read:
                    result["errors"] = ["查询回执尚未核对原始目标，不能确认业务完成。"]
                return result
        result["required"] = len(review_obligations(contract, snapshot["answers"]))
        proof = report.get("plan_delivery")
        if contract["scope"].get("plan_delivery_version") == 1 and (
            not isinstance(proof, dict)
            or proof.get("kind") not in {"steps", "narrative"}
            or not isinstance(report.get("review"), dict)
            or report["review"].get("plan_content") != proof["kind"]
            or proof.get("goal_digest") != contract["digest"]
            or proof.get("response_digest") != snapshot["response_digest"]
        ):
            result["errors"] = ["方案缺少宿主验证的交付记录"]
            return result
        review, errors = validate_goal_review(
            report.get("review"), contract, snapshot, output, file_evidence=file_evidence
        )
        # All projections share the frozen-obligation fence.
        from app.domain.task_lifecycle.plan_selection import selection_goal_coverage_errors

        errors.extend(selection_goal_coverage_errors(contract, rows, review, answers=answers or ()))
        spans = goal_review_spans(contract, snapshot["answers"])
        source_proof = report.get("source_coverage")
        manifest_matches = exact = False
        if isinstance(source_proof, dict):
            manifest_matches, exact = review_manifest_match(
                source_proof, canonical_digest(spans), [span["span_id"] for span in spans]
            )
        if (reviews_at_delivery(contract) or len(spans) > GOAL_REVIEW_BATCH_SIZE) and not exact:
            errors.append("大规模目标缺少完整原文覆盖证明")
        if not _plan_proofs_match(review, report.get("plan_capabilities", [])):
            errors.append("方案缺少与成稿动作一致的宿主能力校验证据")
        goals = review["goals"]
        mode, verified, delivered, issues = review_result(review, errors)
        if direct and mode != "business" and not (
            semantic_read and mode == "reply" and contract["scope"]["completion_mode"] != "business"
        ):
            return result
        return {
            "completed": delivered and report.get("status") == "verified" and report.get("accepted") is True,
            "required": result["required"] if contract.get("obligations") else len(goals),
            "source_required": len(spans),
            "source_coverage_proven": manifest_matches and not errors,
            "verified": verified,
            "mode": mode,
            "errors": issues,
        }
    except (TypeError, ValueError, KeyError):
        result["errors"] = ["原始目标核验报告无效"]
        return result
