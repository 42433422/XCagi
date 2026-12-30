"""Hierarchy feedback helpers for runtime results."""

from __future__ import annotations

from typing import Any

from xcagi_core import WORKBOOK_READER, hierarchy_evidence, hierarchy_goal_ids

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.runtime_receipts import (
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
)


def hierarchy_incomplete_update(hierarchy: dict[str, Any]) -> dict[str, Any]:
    return {
        "error_code": hierarchy.get("error_code") or "hierarchy_incomplete",
        "feedback": "层级任务仍有未核验目标；请继续原任务分解或执行，不能报告整体完成。",
        "pending_goal_node_ids": hierarchy_goal_ids(hierarchy.get("nodes", {}), False)[0],
    }


def _summary(node):
    return {field: node[field] for field in ("parent_node_id", "kind", "state")}


def hierarchy_review_payload(
    hierarchy: dict[str, Any], rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], str]:
    nodes = hierarchy["nodes"]
    evidence = hierarchy_evidence(nodes, rows)
    fields = ("version", "hierarchy_digest", "root_node_id", "all_business_verified")
    task_hierarchy = {
        **{key: hierarchy[key] for key in fields},
        "dependency_digest": canonical_digest(hierarchy["execution_dependencies"]),
        "nodes": {
            key: {**_summary(node), "evidence_ids": sorted(evidence.get(key, ()))}
            for key, node in nodes.items()
        },
    }
    rule = (
        "任务树是执行者提交的目标组织方式，不定义验收范围。逐层对照独立业务回执核验，"
        "再独立检查全部原始请求与约束；已核验子节点不能替代原始目标完整性判断。"
    )
    return task_hierarchy, rule


def revised_reader_calls(
    row: dict[str, Any], calls: list[Any], params: dict[str, Any], input_data: Any,
    revision: dict[str, Any], verified_files: set[Any],
) -> list[dict[str, Any]]:
    """Keep only current, independently checked reader calls for a revised child."""
    active = {
        (item.get("node_id"), item.get("tool_id"), item.get("action"))
        for item in revision.get("active_operations") or []
        if isinstance(item, dict)
    }
    excluded = revision.get("superseded_step_ids") or []
    original = (row.get("tool_id"), row.get("action"))
    return [
        call for call in calls
        if isinstance(call, dict) and original == ("employee", "execute")
        and params.get("employee_id") == WORKBOOK_READER
        and isinstance(input_data, dict) and isinstance(path := input_data.get("file_path"), str)
        and path in verified_files
        and call.get("status") == "completed"
        and call.get("step_id") and call["step_id"] not in excluded
        and (call.get("node_id"), call.get("tool_id"), call.get("action")) in active
        and (call.get("tool_id"), call.get("action")) == original
        and isinstance(child := call.get("params"), dict)
        and child.get("employee_id") == params["employee_id"]
        and isinstance(payload := child.get("input"), dict)
        and payload.get("file_path") == path
        and ((call.get("metadata") or {}).get("verification") or {}).get("status") == "verified"
    ]


def write_goal_unmet(review: dict[str, Any]) -> bool:
    goals = (review.get("review") or {}).get("goals") or []
    return any(
        isinstance(goal, dict) and goal.get("kind") == "write"
        and goal.get("status") not in {"satisfied", "not_applicable"}
        for goal in goals
    )


def has_blocking_receipt(
    rows: list[dict[str, Any]], *, allow_verified_writes: bool = False,
) -> bool:
    # Settled no-effect failures and verified reads leave room for correction.
    # Verified writes require a distinct missing goal bound to the current review.
    for row in rows:
        if receipt_state(row) in {"missing", "skipped"} or receipt_settled_failure(row):
            continue
        read = row.get("read_only")
        allowed = read is True or (allow_verified_writes and read is False)
        if not allowed or not receipt_verified(row):
            return True
    return False


def hierarchy_goal_feedback(hierarchy: dict[str, Any]) -> dict[str, Any]:
    """Project pending goals from the original hierarchy facts."""
    from app.domain.task_lifecycle.hierarchy import hierarchy_page

    page, pagination = hierarchy_page(hierarchy, limit=8)
    nodes = hierarchy["nodes"]
    pending, completed = hierarchy_goal_ids(nodes, True)
    return {
        "feedback": "原任务层级尚未完成。调用 task_plan_read 和 task_plan_revise 按需细化或修订未执行目标，"
        "已证实没有业务效果的失败可保留原节点并用 replacements 关联替代节点；"
        "用 pending_goal_node_ids 按节点读取完整目标，按 next_offset 翻页；"
        "通过原工具入口执行就绪原子目标，仅在全部回执核验后提交完整结果。",
        "hierarchy_digest": hierarchy["hierarchy_digest"],
        "hierarchy_version": hierarchy["version"],
        "pending_goal_node_ids": pending,
        "pending_goal_count": len(pending),
        "hierarchy_page": {**pagination, "nodes": {k: _summary(nodes[k]) for k in page}},
        "completed_goal_node_ids": completed,
        "constraints": "保留已执行任务及原回执；不重做已完成或未知写入。"
        "原始目标、权限、审批、全局预算及递归限制继续生效，达到限制保持未完成。",
        "required_channel": "host_tools",
    }
