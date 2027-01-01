"""Strict goal review schemas and frozen source identities; no execution authority."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Sequence
from datetime import datetime
from functools import cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from xcagi_core import (
    goal_review_schemas,
    goal_source_spans,
    inventory_review_valid,
    obligation_mismatches,
    owned_uploads,
    plan_review_text,
    unique_json_object,
)

GOAL_REVIEW_BATCH_SIZE = 64
MAX_GOAL_REVIEW_ITEMS = 4096
VERIFIER_VERSION = 4
INVENTORY_VERSION = 1
INVENTORY_PROTOCOL = "xcmax.agent-goal-obligations.v1"
REPAIRABLE_GOAL_REVIEW_ERRORS = (
    "goal_id_duplicate:",
    "goal_source_unknown:",
    "goal_source_mismatch:",
    "goal_obligation_unknown:",
    "goal_obligation_changed:",
)


class _GoalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class GoalRequirement(_GoalModel):
    """An independently extracted obligation, never a plan or execution claim."""

    source_id: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=4000)
    kind: Literal["reply", "read", "write", "constraint", "planned_action"]
    acceptance: str = Field(min_length=1, max_length=4000)


class GoalInventoryDraft(_GoalModel):
    obligations: list[GoalRequirement] = Field(min_length=1, max_length=64)
    unresolved: list[str] = Field(max_length=64)


class GoalInventoryJudgment(_GoalModel):
    goal_id: str = Field(min_length=1, max_length=80)
    verdict: Literal["supported", "unsupported"]
    reason: str = Field(min_length=1, max_length=4000)


class GoalInventoryReview(_GoalModel):
    obligations: list[GoalInventoryJudgment] = Field(min_length=1, max_length=64)
    omissions: list[GoalRequirement] = Field(max_length=64)
    unresolved: list[str] = Field(max_length=64)


class GoalInventoryBatchDraft(GoalInventoryDraft):
    obligations: list[GoalRequirement] = Field(max_length=GOAL_REVIEW_BATCH_SIZE)


class GoalInventoryBatchReview(GoalInventoryReview):
    obligations: list[GoalInventoryJudgment] = Field(max_length=GOAL_REVIEW_BATCH_SIZE)


def unique_goal_json(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return unique_json_object(pairs, "Duplicate key in goal review JSON")


def goal_json_text(value: str) -> str:
    text = value.strip()
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].lower() in {"```", "```json"} and lines[-1] == "```":
        return "\n".join(lines[1:-1]).strip()
    return text


def readonly_goal_response_text(raw: dict[str, Any]) -> str:
    """Accept text and reasoning only, never executable calls."""
    try:
        text = plan_review_text(raw.get("output"))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "Goal response contains a tool request, refusal or invalid content"
        ) from exc
    if text is None:
        raise ValueError("Goal response contains a tool request, refusal or invalid content")
    return text


def decode_review_json(text: str, *, finite: bool = True) -> Any:
    value = json.loads(goal_json_text(text), object_pairs_hook=unique_goal_json)
    if finite:
        json.dumps(value, allow_nan=False)
    return value


def goal_inventory_response(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("status") != "completed":
        raise ValueError("Goal inventory response is incomplete")
    value = decode_review_json(readonly_goal_response_text(raw))
    if not isinstance(value, dict):
        raise ValueError("Goal inventory response must be an object")
    return value


def inventory_obligations(
    contract: dict[str, Any],
    draft: Any,
    answers: Sequence[dict[str, Any]] = (),
    *,
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Bind model meaning to exact original sources and host-generated stable IDs."""
    schema = GoalInventoryDraft if source_batch is None else GoalInventoryBatchDraft
    parsed = schema.model_validate(draft)
    if parsed.unresolved:
        raise ValueError("Goal inventory has unresolved original requirements")
    return _bind_inventory_goals(contract, parsed.obligations, answers, source_batch)


def _bind_inventory_goals(
    contract: dict[str, Any],
    requirements: Sequence[GoalRequirement],
    answers: Sequence[dict[str, Any]],
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    sources = goal_source_catalogue(contract, answers)
    obligations = []
    seen = set()
    for requirement in requirements:
        row = requirement.model_dump()
        source = sources.get(requirement.source_id)
        if (
            source is None
            or requirement.source not in source["text"]
            or requirement.kind not in source["allowed_kinds"]
            or source_batch is not None
            and not any(
                span["source_id"] == requirement.source_id and requirement.source in span["text"]
                for span in source_batch
            )
        ):
            raise ValueError("Goal inventory changes an original source or its authority")
        identity = "goal_" + canonical_digest(row)[:40]
        if identity in seen:
            raise ValueError("Goal inventory repeats an obligation")
        seen.add(identity)
        obligations.append({"goal_id": identity, **row})
    if source_batch is None and not ({"request", "objective"} & sources.keys()) <= {
        row["source_id"] for row in obligations
    }:
        raise ValueError("Goal inventory omits the current request or host objective")
    return obligations


def reviewed_inventory_obligations(
    contract: dict[str, Any],
    draft: Any,
    assessment: Any,
    answers: Sequence[dict[str, Any]] = (),
    *,
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    obligations = inventory_obligations(contract, draft, answers, source_batch=source_batch)
    validate_inventory_assessment(obligations, assessment, source_batch is not None)
    return obligations


def validate_inventory_assessment(obligations: list[dict[str, Any]], assessment: Any, batched: bool) -> None:
    """Review only the just-bound original draft, never candidate IDs from a request."""
    schema = GoalInventoryBatchReview if batched else GoalInventoryReview
    if not inventory_review_valid(obligations, schema.model_validate(assessment)):
        raise ValueError(
            "Independent goal inventory review found omitted or unsupported obligations"
        )


def validate_inventory_goals(
    contract: dict[str, Any], goals: list[dict[str, Any]], answers: Sequence[dict[str, Any]]
) -> None:
    if not 1 <= len(goals) <= MAX_GOAL_REVIEW_ITEMS:
        raise ValueError("Invalid original goal inventory size")
    requirements = [
        GoalRequirement.model_validate(
            {key: value for key, value in row.items() if key != "goal_id"}
        )
        for row in goals
    ]
    if _bind_inventory_goals(contract, requirements, answers) != goals:
        raise ValueError("Goal inventory stable identities changed")


def validate_inventory_contract(contract: dict[str, Any]) -> None:
    """Validate the embedded commitment; live use additionally reads original SQL calls."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    inventory = contract.get("obligations")
    if inventory is None:
        return  # Legacy raw contracts remain readable, never sufficient for completion.
    if (
        not isinstance(inventory, dict)
        or set(inventory)
        != {"protocol", "goal_digest", "answers", "goals", "sources", "evidence_level", "digest"}
        or inventory.get("protocol") != INVENTORY_PROTOCOL
        or inventory.get("evidence_level") != "model_inference"
        or not isinstance(inventory.get("answers"), list)
        or not isinstance(inventory.get("goals"), list)
        or not isinstance(inventory.get("sources"), dict)
        or set(inventory["sources"]) != {"extract", "review"}
        or inventory.get("digest")
        != canonical_digest({key: value for key, value in inventory.items() if key != "digest"})
    ):
        raise ValueError("Invalid original goal inventory commitment")
    raw = {key: value for key, value in contract.items() if key not in {"obligations", "digest"}}
    if inventory["goal_digest"] != canonical_digest(raw):
        raise ValueError("Goal inventory belongs to another original request")
    validate_inventory_goals(contract, inventory["goals"], inventory["answers"])


def obligation_review_errors(
    contract: dict[str, Any],
    goals: Sequence[Any],
    answers: Sequence[dict[str, Any]],
    *,
    require_completion: bool,
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[str]:
    inventory = contract.get("obligations")
    if not isinstance(inventory, dict) or not isinstance(inventory.get("goals"), list):
        return []  # Legacy fact/provenance diagnostics do not grant global completion.
    expected = {
        row["goal_id"]: (row["source_id"], row["kind"], row["source"])
        for row in review_obligations(contract, answers, source_batch=source_batch)
    }
    actual = [
        (goal.goal_id, (goal.source_id, goal.kind, goal.source))
        for goal in goals
        if not goal.goal_id.startswith("global:")
    ]
    errors = obligation_mismatches(expected, actual)
    if require_completion:
        seen = {identity for identity, _ in actual}
        errors.extend(
            f"goal_obligation_missing: 原冻结目标 {identity} 未提供逐项核验"
            for identity in expected.keys() - seen
        )
    return errors


def reviews_at_delivery(contract: dict[str, Any]) -> bool:
    """New host-bound tasks review original sources after execution."""
    return contract.get("request", {}).get("review_at_delivery") is True


def review_obligations(
    contract: dict[str, Any],
    answers: Sequence[dict[str, Any]] = (),
    *,
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Later host answers add full-source constraints without replacing original IDs."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    inventory = contract.get("obligations") or {}
    if not inventory:
        if reviews_at_delivery(contract):
            return []  # The independent final reviewer derives obligations from original sources.
        raise ValueError(
            "goal_inventory_missing: original obligations were not frozen before execution"
        )
    original = inventory.get("answers") or []
    if list(answers[: len(original)]) != original:
        raise ValueError("Original goal clarification sources changed")
    goals = list(inventory.get("goals") or [])
    for answer in answers[len(original) :]:
        goals.append({
            "goal_id": "answer_" + canonical_digest(answer)[:40],
            "source_id": answer["source_id"],
            "source": answer["answer"].strip(),
            "kind": "constraint",
            "acceptance": "核对该宿主补答对原目标的澄清、否定和限制；不得替换原目标或授予新的业务权限",
        })
    if source_batch is None:
        return goals
    return [
        row
        for row in goals
        if any(
            row["source_id"] == span["source_id"] and row["source"] in span["text"]
            for span in source_batch
        )
    ]


class PlanToolAction(_GoalModel):
    node_id: str = Field(min_length=1, max_length=80)
    tool_id: str = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=200)
    params: dict[str, Any]
    depends_on: list[str] = Field(default_factory=list, max_length=64)
    approval_required: bool


class PlannedToolCall(PlanToolAction):
    response_excerpt: str = Field(
        min_length=1, max_length=4000, description="当前成稿中包含该动作的原文"
    )


class PlannedNavigation(_GoalModel):
    navigation_id: str = Field(min_length=1, max_length=80)
    response_excerpt: str = Field(min_length=1, max_length=4000)


class FileCitation(_GoalModel):
    evidence_id: str = Field(min_length=1, max_length=200)
    source_excerpt: str = Field(
        min_length=1, max_length=4000, description="宿主文件证据中的连续原文"
    )
    response_excerpt: str = Field(
        min_length=1, max_length=4000, description="由该文件证据支撑的当前成稿原文"
    )


class ReadCitation(FileCitation):
    source_excerpt: str = Field(min_length=1, max_length=800, description="该次实查 content 中支持结论的连续原文")
    response_excerpt: str = Field(min_length=1, max_length=800, description="原文支持的本轮答复片段")


class GoalAssessment(_GoalModel):
    goal_id: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=4000)
    source_span_ids: list[str] = Field(default_factory=list, max_length=1)
    kind: Literal["reply", "read", "write", "constraint", "planned_action"]
    status: Literal["satisfied", "unmet", "not_applicable"]
    evidence_ids: list[str] = Field(max_length=256)
    reason: str = Field(min_length=1, max_length=4000)
    planned_calls: list[PlannedToolCall] = Field(
        default_factory=list,
        max_length=64,
        description="planned_action 的业务动作契约。纯文字方案使用 reply。",
    )
    planned_navigation: list[PlannedNavigation] = Field(
        default_factory=list,
        max_length=20,
        description="planned_action 的人工页面入口和成稿原文。",
    )
    file_basis: Literal["independent", "passages", "complete"] | None = Field(
        default=None,
        description=(
            "independent：目标与成稿均不依赖附件事实；passages：依赖附件局部内容；"
            "complete：汇总、比较或完整性声明需要完整范围。历史助手答复不属于文件证据。"
        ),
    )
    read_citations: list[ReadCitation] = Field(default_factory=list, max_length=64)
    file_citations: list[FileCitation] = Field(
        default_factory=list,
        max_length=64,
        description="逐项关联成稿事实与实际文件引文。缺少所需来源时目标为 unmet。",
    )


class GoalReview(_GoalModel):
    """A non-executing semantic assessment, constrained by host receipt validation."""

    goals: list[GoalAssessment] = Field(min_length=1, max_length=MAX_GOAL_REVIEW_ITEMS)
    violations: list[str] = Field(max_length=MAX_GOAL_REVIEW_ITEMS)
    uncovered_sources: list[str] = Field(max_length=MAX_GOAL_REVIEW_ITEMS)
    feedback: str = Field(max_length=256000)
    feedback_disposition: Literal["none", "advisory", "blocking"] | None = None
    plan_content: Literal["steps", "narrative"] | None = Field(
        default=None,
        description=(
            "从原始要求与成稿独立识别方案类型。出现或要求具体工具、参数或产品入口时为 steps，"
            "包括尚未核实的具体声明。narrative 仅用于与产品能力无关的文字方案。"
        ),
    )


def _review_result_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Expose original descendants to semantic review without granting fact authority.

    The digest belongs to the full SQL manifest, not to this redacted prompt view.
    Historical attempts and control acknowledgements retain their references,
    but only a current independently verified call supplies inline business facts.
    """
    projected = copy.deepcopy(manifest)
    projected["source_manifest_digest"] = projected.pop("digest", None)
    for source in projected.get("sources") or []:
        verified_source = (
            source.get("verification_status") == "verified"
            and source.get("execution_status") == "completed"
        )
        for item in source.get("evidence") or []:
            verified = (
                verified_source
                and item.get("current_attempt") is True
                and item.get("execution_status") == "completed"
                and item.get("verification_status") == "verified"
            )
            item["independently_verified"] = verified
            if not verified or item.get("inline_complete") is not True:
                item.pop("output", None)
    return projected


def read_evidence_ids(rows: list[dict[str, Any]]) -> set[str]:
    """Host-admissible read receipts shared by reviewer view and goal gate."""
    from app.domain.task_lifecycle.runtime_receipts import receipt_read_complete

    read_rows = [
        dict(row, child_run_id=row["evidence_id"], child_task_id=row["task_id"])
        for row in rows
        if isinstance(row.get("evidence_id"), str) and row.get("evidence_id")
        and isinstance(row.get("task_id"), str) and row.get("task_id")
        and isinstance(row.get("fingerprint"), str) and row.get("fingerprint")
        and isinstance(row.get("receipt"), dict)
    ]
    return {
        row["child_run_id"]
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


def _public_result(row):
    """Bind one successful external retrieval to its original task, arguments and observation time."""
    params, receipt = row["params"], row["receipt"]
    match receipt.get("tool_calls"):
        case [{"status": "completed", "output": {"success": True, "data": dict(data)}} as call]:
            if not all(call.get(k) == row[k] for k in ("tool_id", "action", "params")):
                return None
        case _:
            return None
    try:
        observed = datetime.fromisoformat(data["retrieved_at"])
        if not (datetime.fromisoformat(row["created_at"]) <= observed <= datetime.fromisoformat(receipt["child_updated_at"])):
            return None
        if row["action"] == "document":
            key = "file" if "file" in params else "url"
            if key == "file" and (data.get("document_arguments") != {"file": params[key]} or not data.get("reader")):
                return None
            return data if params == {key: data[key], "read_id": data["read_id"]} and data[key] else None
        if (data["read_id"] == row["task_id"] and data["query"] and data["query_field"]
                and all(data[k] == params[k] for k in ("query", "documentation", "endpoint", "tool"))
                and data["query_field"] not in data["defaults"]
                and data["arguments"] == {**data["defaults"], data["query_field"]: params["query"]}):
            return data
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _citation_text(text: str) -> str:
    """Fold layout whitespace without joining words, numbers or URL fragments."""
    parts = re.split(r"(https?://\S+)", " ".join(text.split()), flags=re.I)
    # Paragraph spacing after a Chinese sentence terminator is optional.
    parts[::2] = [re.sub(r"(?<=[。！？；]) ", "", part) for part in parts[::2]]
    return "".join(parts)


def _citation_metadata(data):
    return {
        _citation_text(value) for src in [data, *(data.get("sources") or ())] if isinstance(src, dict)
        for value in (src.get("url"), src.get("file"), src.get("title")) if isinstance(value, str)
    }


def _contains_excerpt(text, excerpt):
    """Accept a contiguous quote only at intact numeric and URL boundaries."""
    if not excerpt or excerpt not in text:
        return False
    links = [
        (m.start(), m.start() + len(m[0].rstrip(".,;:!?)]}")))
        for m in re.finditer(r"https?://[^\s<>\]【】（），；。“”]+", text, re.I)
    ]
    for occurrence in re.finditer(re.escape(excerpt), text):
        start, end = occurrence.span()
        if excerpt[0].isdecimal() and re.search(r"(?:\d[.,]?|[−+-])$", text[max(0, start - 2):start]):
            continue
        if excerpt[-1].isdecimal() and re.match(r"(?:[.,]?\d|[%％])", text[end:end + 2]):
            continue
        if not any(a < start < b or a < end < b for a, b in links):
            return True
    return False


def _conflicting_quantities(original, reply):
    """Compare only two isolated literals in identical units. Never infer a conversion."""
    from decimal import Decimal

    quantity = r"([+-]?\d+(?:\.\d+)?) ?([^\W\d_]+|[%％])"
    left, right = re.fullmatch(quantity, original), re.fullmatch(quantity, reply)
    return bool(left and right and left[2] == right[2] and Decimal(left[1]) != Decimal(right[1]))


def read_citation_issue(goal, selected, evidence, read_ids, output, request) -> str:
    """Check all host bindings before diagnosing any correctable excerpt errors."""
    citations = goal.read_citations
    metadata_only = {}
    if goal.kind == "reply" and goal.status == "satisfied" and citations:
        inputs = request.get("input_data")
        previous = inputs.get("previous_task") if isinstance(inputs, dict) else None
        if not isinstance(previous, dict) or not previous.get("source_run_id") or selected != {"response"}:
            return "证据绑定，缺少上一轮已核验的原任务"
        steps = {
            step["child_run_id"]: step for step in previous.get("verified_steps", ())
            if isinstance(step, dict) and step.get("child_run_id") and step.get("observed_at")
            and isinstance(step.get("content"), str) and step.get("tool_id") == "external_mcp"
            and step.get("action") in ("read", "document")
        }
        contents = {key: step["content"] for key, step in steps.items()}
        metadata_only = {key: _citation_metadata(step) for key, step in steps.items()}
    elif goal.kind != "read" or goal.status != "satisfied":
        return "证据绑定，此目标不接受公开检索引文" if citations else ""
    else:
        contents = {}
        for key in sorted(selected & evidence.keys()):
            row = evidence[key]
            if row["tool_id"] != "external_mcp" or row["action"] not in {"read", "document"}:
                continue
            data = _public_result(row) if key in read_ids else None
            if not data or not isinstance(data.get("content"), str) or not data["content"].strip():
                return f"证据绑定，{key} 的实发参数、时点或回执正文未通过核验"
            contents[key] = data["content"]
            metadata_only[key] = _citation_metadata(data)
            if row["action"] == "document":
                parent = next((r for k, r in evidence.items() if k in read_ids and r["task_id"] == data["read_id"]
                               and r["tool_id"] == row["tool_id"] and r["action"] == "read"), None)
                origin = _public_result(parent) if parent else None
                field = "file" if "file" in row["params"] else "url"
                if (not origin or (field == "file" and origin.get("reader") != data["reader"])
                        or not all(origin.get(k) == data.get(k) for k in (
                            "documentation", "endpoint", "tool", "contract", "query", "arguments", "query_field", "defaults"))
                        or origin.get("retrieved_at") != data.get("read_at")
                        or not any(isinstance(s, dict) and s.get(field) == data[field] for s in origin.get("sources") or ())):
                    return f"证据绑定，{key} 与原检索的来源、参数或时间不一致"
    cited = {item.evidence_id for item in citations}
    if cited - contents.keys():
        return "证据绑定，引文引用了目标以外的回执"
    missing = sorted(contents.keys() - cited) if goal.kind == "read" else []
    texts = {key: _citation_text(contents[key]) for key in cited}
    response = _citation_text(output) if citations else ""
    source, reply, conflicts = set(), set(), set()
    for item in citations:
        key = item.evidence_id
        excerpt = _citation_text(item.source_excerpt)
        if (not _contains_excerpt(texts[key], excerpt) or excerpt in metadata_only.get(key, ())
                or re.fullmatch(r"https?://\S+", excerpt, re.I)):
            source.add(key)
        answer = _citation_text(item.response_excerpt)
        if not _contains_excerpt(response, answer):
            reply.add(key)
        elif key not in source and _conflicting_quantities(excerpt, answer):
            conflicts.add(key)
    issues = []
    if conflicts:
        issues.append("同单位数值冲突，" + "、".join(sorted(conflicts)) + " 的原文和答复数值不一致")
    if missing:
        issues.append("缺少引文，补齐 " + "、".join(missing))
    if source:
        issues.append("原文摘录，" + "、".join(sorted(source)) + " 仅可逐字摘自对应 content，不能抄 sources 或 JSON")
    if reply:
        issues.append("答复摘录，" + "、".join(sorted(reply)) + " 须逐字摘自 response，保留 Markdown 标记或仅取标记内的连续短句")
    return "。".join(issues)


def review_evidence_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Send outcome facts once; keep full receipts for host-side verification."""
    def fields(item: dict, *keys: str) -> dict:
        return {key: item.get(key) for key in keys}

    read_ids = read_evidence_ids(rows)
    view = []
    for row in rows:
        receipt = row["receipt"]
        verification = receipt.get("verification") or {}
        calls = []
        for call in receipt.get("tool_calls") or []:
            item = fields(call, "tool_id", "action", "status", "output", "error")
            if call.get("params") != row.get("params"):
                item["params"] = call.get("params")
            calls.append(item)
        projected = fields(
            receipt, "success", "verified", "status", "message",
            "pending_approval", "needs_user_input", "reconciliation_required",
        )
        if isinstance(manifest := receipt.get("result_manifest"), dict):
            projected["result_manifest"] = _review_result_manifest(manifest)
        projected["verification"] = fields(verification, "status", "accepted") | {
            "steps": [
                fields(step, "status", "accepted", "code", "checks")
                for step in verification.get("steps") or []
            ]
        }
        projected["tool_calls"] = calls
        projected["artifacts"] = [
            fields(artifact, "artifact_id", "artifact_type", "name", "uri", "mime_type")
            | {"sha256": (artifact.get("metadata") or {}).get("sha256")}
            for artifact in receipt.get("artifacts") or []
        ]
        keys = ("evidence_id", "tool_id", "action", "params", "read_only", "state")
        view.append({
            **{key: row[key] for key in keys},
            "read_complete": row["evidence_id"] in read_ids,
            "receipt": projected,
        })
    return view


def goal_source_catalogue(
    contract: dict[str, Any], answers: Sequence[dict[str, Any]] = ()
) -> dict[str, dict[str, Any]]:
    """Derive locatable obligations from frozen user input, never assistant/tool claims."""
    kinds = ["reply", "constraint"] + (
        ["planned_action"]
        if contract["scope"].get("requested_deliverable") == "action_plan"
        else ["read", "write"]
    )
    sources = {
        "request": {"text": contract["request"]["text"], "role": "user", "allowed_kinds": kinds}
    }
    if reviews_at_delivery(contract):
        for upload_id, _, text in owned_uploads(contract["request"].get("attachments"), True):
            sources.setdefault(
                f"attachment:{upload_id}",
                {"text": text, "role": "attachment", "allowed_kinds": ["reply", "constraint"]},
            )
    for row in answers:
        identity, text = row.get("source_id"), row.get("answer")
        if (
            isinstance(identity, str)
            and identity.startswith("answer:")
            and identity != "answer:"
            and identity not in sources
            and isinstance(text, str)
            and text.strip()
        ):
            sources[identity] = {"text": text, "role": "user", "allowed_kinds": kinds}
    constraints = contract["scope"].get("constraints") or {}
    if constraints:
        sources["host:constraints"] = {
            "text": json.dumps(constraints, ensure_ascii=False, sort_keys=True, allow_nan=False),
            "role": "host",
            "allowed_kinds": ["constraint"],
        }
    objective = constraints.get("objective")
    if isinstance(objective, str) and objective.strip():
        sources["objective"] = {
            "text": objective,
            "role": "host",
            "allowed_kinds": ["read", "write"],
        }
    for index, row in enumerate(contract["request"].get("history") or []):
        if (
            isinstance(row, dict)
            and row.get("role") == "user"
            and isinstance(row.get("content"), str)
            and row["content"].strip()
        ):
            sources[f"history:{index}:user"] = {
                "text": row["content"],
                "role": "user",
                "allowed_kinds": ["reply", "constraint"],
            }
    return sources


def normalize_review_provenance(raw: Any, contract: dict[str, Any]) -> Any:
    """Normalize current-request aliases only for verbatim frozen request text."""
    if not isinstance(raw, dict) or not isinstance(raw.get("goals"), list):
        return raw
    request = contract["request"]["text"]
    for goal in raw["goals"]:
        if (
            isinstance(goal, dict)
            and goal.get("source_id") in {"original_request", "input", "user_request"}
            and isinstance(goal.get("source"), str)
            and goal["source"] in request
        ):
            goal["source_id"] = "request"
        elif isinstance(goal, dict) and goal.get("source_id") == "history":
            matches = [
                key
                for key, value in goal_source_catalogue(contract).items()
                if key.startswith("history:")
                and isinstance(goal.get("source"), str)
                and goal["source"] in value["text"]
            ]
            if len(matches) == 1:
                goal["source_id"] = matches[0]
    return raw


def goal_review_spans(
    contract: dict[str, Any], answers: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """Partition original text for transport. Only the reviewer identifies obligations."""
    return goal_source_spans(goal_source_catalogue(contract, answers), MAX_GOAL_REVIEW_ITEMS)


def review_judgments(review: dict[str, Any]) -> dict[str, Any]:
    """Only identifiers and verbatim source bindings may change during repair."""
    return {
        **review,
        "goals": [
            {
                key: value
                for key, value in goal.items()
                if key not in {"goal_id", "source_id", "source"}
                and not (key == "source_span_ids" and not value)
            }
            for goal in review["goals"]
        ],
    }


def preserves_source_bindings(
    previous: dict[str, Any],
    review: dict[str, Any],
    sources: dict[str, dict[str, Any]],
) -> bool:
    for before, after in zip(previous["goals"], review["goals"], strict=True):
        quote = before["source"]
        if quote in sources.get(before["source_id"], {}).get("text", ""):
            if (before["source_id"], quote) != (after["source_id"], after["source"]):
                return False
        elif (
            any(quote in source["text"] for source in sources.values()) and quote != after["source"]
        ):
            return False
    return True


_REFERENCE_PREFIX = re.compile(r"^\[原文消息 #[^\]]*\]\n?")
_LANGUAGE_MENTION = re.compile(
    r"英文|英语|中文|汉语|简体|繁体|日文|日语|韩文|韩语|德文|德语|法文|法语|"
    r"西班牙文|西班牙语|俄文|俄语|葡萄牙语|English|Chinese|Japanese|Korean|German|"
    r"French|Spanish|Russian|Portuguese",
    re.IGNORECASE,
)
_REVISION_CUE = re.compile(
    r"(?:再|更)(?:正式|简洁|详细|礼貌|专业|口语|生动)"
    r"|(?:润色|重写|改写|缩写|扩写|调整|修改|补充|完善)"
    r"(?:一下|一遍)?(?:这封|该|上述|上一版|这个)?(?:邮件|正文|文案|回复|回答|内容|方案|措辞|语气|格式)",
)


def _dominant_script(text: str) -> str:
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if cjk >= 8 and cjk * 4 >= latin:
        return "zh"
    if latin >= 40 and latin * 4 >= cjk:
        return "en"
    return ""


def _established_language(request: dict[str, Any]) -> str:
    if _LANGUAGE_MENTION.search(str(request.get("text") or "")):
        return ""
    for row in reversed(request.get("history") or []):
        if isinstance(row, dict) and row.get("role") == "assistant":
            content = _REFERENCE_PREFIX.sub("", str(row.get("content") or ""))
            if script := _dominant_script(content):
                return script
    return ""


def language_continuity_feedback(request: dict[str, Any], response: str) -> str:
    """Reject a revised deliverable that silently switches its established language."""
    if not _REVISION_CUE.search(str(request.get("text") or "")):
        return ""
    expected = _established_language(request)
    actual = _dominant_script(response)
    if not expected or not actual or expected == actual:
        return ""
    name = "英文" if expected == "en" else "中文"
    return f"上一版成稿使用{name}，本轮未要求更换成稿语言；请沿用{name}重写完整成稿。"


def plan_navigation_entries(contract: dict[str, Any]) -> list[dict[str, Any]]:
    if contract["scope"].get("requested_deliverable") != "action_plan":
        return []
    return next(
        (
            evidence["entries"]
            for evidence in contract["request"].get("context_evidence") or []
            if evidence.get("source") == "desktop_navigation"
        ),
        [],
    )


@cache
def _review_template() -> str:
    # Only the static Pydantic definition is shared across principals.
    return json.dumps(GoalReview.model_json_schema(), ensure_ascii=False, allow_nan=False)


def review_schema(contract: dict[str, Any], **options: Any) -> dict[str, Any]:
    return review_inputs(contract, **options)[0]


def review_inputs(
    contract: dict[str, Any],
    *,
    action_catalog: dict[str, list[str]] | None = None,
    file_evidence: dict[str, dict[str, Any]] | None = None,
    receipt_ids: tuple[str, ...] = (),
    source_block_ids: tuple[str, ...] = (),
    response_block_ids: tuple[str, ...] = (),
    answers: Sequence[dict[str, Any]] = (),
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Bind the advertised schema and citation checks to the same host snapshot."""
    sources = goal_source_catalogue(contract, answers)
    entries = plan_navigation_entries(contract)
    scope = contract["scope"]
    advertised, wire = goal_review_schemas(_review_template(), {
        "batch": GOAL_REVIEW_BATCH_SIZE,
        "sources": [(key, row["allowed_kinds"]) for key, row in sources.items()],
        "receipts": receipt_ids,
        "plan": scope.get("requested_deliverable") == "action_plan",
        "delivery": scope.get("plan_delivery_version") == 1,
        "actions": None if action_catalog is None else list(action_catalog.items()),
        "navigation": [entry["id"] for entry in entries],
        "files": file_evidence is not None,
        "blocks": source_block_ids,
        "responses": response_block_ids,
    })
    return json.loads(advertised), json.loads(wire) if wire else None, sources, entries
