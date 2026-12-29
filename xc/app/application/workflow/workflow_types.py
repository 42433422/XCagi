from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Literal, cast

from xcagi_core import (
    WorkflowSchedule,
    merge_workflow_state,
    plan_profile,
    type_matches,
    workflow_node_update,
)

from app.application.agent_orchestrator.run_model_support import record_layout

RiskLevel = Literal["low", "medium", "high"]

MergeSemantics = Literal["set", "append", "merge_dict"]


def normalize_workflow_risk(value: object, *, default: RiskLevel = "medium") -> RiskLevel:
    """Normalize untrusted plan metadata to the workflow risk literal."""
    text = str(value or default).strip().lower()
    if text in {"low", "medium", "high"}:
        return cast(RiskLevel, text)
    return default


@dataclass(frozen=True)
class StateField:
    """为 runtime_context 中一个 key 声明其类型与合并语义。

    - ``type``：期望的类型（str/int/float/bool/list/dict）或任意可调用谓词；None 表示不校验。
    - ``merge``：节点写入该 key 时的合并语义，默认 "set"。
    """

    key: str
    type: Any = None
    merge: MergeSemantics = "set"


@dataclass
class StateSchema:
    """类型化 StateSchema：为 runtime_context 的 key 集合声明类型与合并语义。"""

    fields: dict[str, StateField] = field(default_factory=dict)

    def declare(
        self,
        key: str,
        type: Any = None,
        merge: MergeSemantics = "set",
    ) -> StateSchema:
        self.fields[key] = StateField(key=key, type=type, merge=merge)
        return self

    def get(self, key: str) -> StateField | None:
        return self.fields.get(key)

    def contribute(self, update: dict[str, Any], output: dict[str, Any], internal: frozenset[str]) -> None:
        workflow_node_update(update, self.fields, output, internal, _type_matches, _describe_type)


_JSON_TYPES = {bool: "boolean", int: "integer", float: "number", str: "string", list: "array", dict: "object"}


def _type_matches(value: Any, expected: Any) -> bool:
    if expected is None:
        return True
    if type(expected) is type and expected in _JSON_TYPES:
        return type_matches(value, _JSON_TYPES[expected])
    if isinstance(expected, type):
        return isinstance(value, expected)
    if callable(expected):
        try:
            return bool(expected(value))
        except (ValueError, TypeError):
            return False
    return False


def _describe_type(expected: Any) -> str:
    return getattr(expected, "__name__", str(expected))


def apply_state_schema(
    context: dict[str, Any],
    schema: StateSchema,
    writes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """校验 context 并合并节点写入的状态。

    - 对 ``writes`` 中每个 key：按 schema 声明的类型校验，再按 merge 语义归并进 context。
      （未在 schema 中声明的 key 走默认 "set"，不校验。）
    - 对 context 中已存在、但本轮 ``writes`` 未涉及的 schema key 做类型校验。
    - 类型或合并语义不符时抛出带明确信息的 ValueError，绝不静默丢数据。
    """
    return merge_workflow_state(
        dict(context or {}), schema.fields if schema is not None else {}, writes or {},
        _type_matches, _describe_type,
    )


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class ApprovalTrigger(str, Enum):
    ALWAYS = "always"
    NEVER = "never"
    CONDITIONAL = "conditional"


@dataclass
class ApprovalRule:
    tool_id: str
    action: str
    trigger: ApprovalTrigger = ApprovalTrigger.NEVER
    conditions: dict[str, Any] = field(default_factory=dict)
    description: str = ""


@dataclass
class ApprovalRequest:
    request_id: str
    plan_id: str
    node_id: str
    tool_id: str
    action: str
    params: dict[str, Any]
    status: ApprovalStatus
    created_at: datetime
    approved_at: datetime | None = None
    rejected_at: datetime | None = None
    approver_comment: str = ""
    tenant_id: int | None = None


@dataclass
class Branch:
    """条件边：按上一节点 output 匹配决定后续节点。

    - ``target``：后续节点 id。
    - ``condition``：匹配描述，如 ``{"key": "low_stock", "equals": true}`` 或
      ``{"key": "status", "equals": "ok"}``。
    """

    target: str
    condition: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkflowNode:
    node_id: str
    tool_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    risk: RiskLevel = "low"
    idempotent: bool = False
    description: str = ""
    depends_on: list[str] = field(default_factory=list)
    # ``next`` 为无条件默认后继；``branches`` 为按 output 匹配的条件后继。
    next: str | None = None
    branches: list[Branch] = field(default_factory=list)


@dataclass
class PlanGraph:
    plan_id: str
    intent: str
    todo_steps: list[str] = field(default_factory=list)
    nodes: list[WorkflowNode] = field(default_factory=list)
    risk_level: RiskLevel = "low"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class NodeExecutionResult:
    node_id: str
    success: bool
    tool_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    retries: int = 0
    retryable: bool = True
    recovery_hint: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    attempts: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class WorkflowRunResult:
    plan_id: str
    success: bool
    node_results: list[NodeExecutionResult] = field(default_factory=list)
    final_context: dict[str, Any] = field(default_factory=dict)
    message: str = ""


def database_restore_error(plan: PlanGraph) -> str | None:
    operations = [(node.tool_id, node.action) for node in plan.nodes]
    if operations.count(("system_maintenance", "restore_database")) > 1:
        return "数据库恢复只能包含一个 restore_database 节点；审批由正常风险门控处理，不能作为第二次恢复。"
    return None


def plan_graph_profile(
    plan: PlanGraph, *, parents: dict[str, set[str]] | None = None
) -> tuple[list[int], str | None, int, int]:
    """Validate once and report order, error, distinct edges and critical path length."""
    for field_name in ("plan_id", "intent", "nodes"):
        if not getattr(plan, field_name):
            return [], f"{field_name} 不能为空", 0, 0
    if error := database_restore_error(plan):
        return [], error, 0, 0
    return plan_profile(plan.nodes, parents)


def _plan_order(plan: PlanGraph) -> tuple[list[int], str | None]:
    return plan_graph_profile(plan)[:2]


def workflow_schedule(
    plan: PlanGraph,
    order: list[int],
    *,
    writers: set[str] | None = None,
    implicit: list[tuple[str, str]] | None = None,
) -> WorkflowSchedule:
    """Project only validated edges into Rust. Business payloads stay with the host."""
    extra: dict[str, list[str]] = {}
    for source, target in implicit or ():
        extra.setdefault(target, []).append(source)
    return WorkflowSchedule(
        [
            (
                node.node_id,
                [*node.depends_on, *extra.get(node.node_id, ())],
                [b.target for b in node.branches or ()] + ([node.next] if node.next else []),
                writers is not None and node.node_id in writers,
            )
            for node in plan.nodes
        ],
        order,
    )


def validate_plan_graph(plan: PlanGraph) -> str | None:
    return _plan_order(plan)[1]


def step_plan_nodes(plan: PlanGraph) -> tuple[list[WorkflowNode], str | None]:
    """Validate once and return the original nodes in dependency-layer order."""
    if not plan.nodes:
        return [], None
    order, error = _plan_order(plan)
    return [plan.nodes[i] for i in order], error


# Bind the persisted order once. Malformed nodes and missing branch targets
# must fail closed instead of silently shortening an approved graph.
_SNAPSHOT = ("snapshot", copy.deepcopy)
_BRANCH = record_layout(Branch, "target", target=("required", None), condition=_SNAPSHOT)
_NODE = record_layout(
    WorkflowNode, "node_id", risk=("convert", normalize_workflow_risk),
    params=_SNAPSHOT, depends_on=("snapshot_list", list), next=("literal", None), branches=("plan_nodes", _BRANCH),
)
_PLAN = record_layout(
    PlanGraph, ("plan_id", "intent", "todo_steps", "risk_level", "metadata", "nodes"),
    metadata=_SNAPSHOT, todo_steps=("snapshot_list", list), risk_level=("convert", normalize_workflow_risk),
    nodes=("plan_nodes", _NODE),
)


def plan_to_dict(plan: PlanGraph) -> dict[str, Any]:
    """Detach the durable snapshot from mutable input, approval and routing data."""
    return cast(dict[str, Any], _PLAN.dump(plan))


def plan_fingerprint(plan: PlanGraph) -> str:
    """Stable digest used to bind approvals and resumable checkpoints to one graph."""
    return plan_snapshot_fingerprint(plan_to_dict(plan))


def plan_snapshot_fingerprint(payload: dict[str, Any]) -> str:
    """Bind an already detached plan without altering its diagnostic snapshot."""
    # Timings and diagnostic attempt counters cannot change execution authority.
    # The reviewed goal evidence and every business/approval field remain bound;
    # the durable run snapshot CAS still includes all observational metadata.
    metadata = dict(payload.get("metadata") or {})
    for key in ("planning_diagnostics", "goal_coverage_trace", "plan_shape_repair_trace"):
        metadata.pop(key, None)
    encoded = json.dumps(
        {**payload, "metadata": metadata}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def plan_from_dict(data: dict[str, Any] | PlanGraph | None) -> PlanGraph | None:
    """从序列化快照或已验证的图还原独立 ``PlanGraph``；无数据时返回 ``None``。"""
    if not data:
        return None
    if isinstance(data, PlanGraph):
        return copy.deepcopy(data)
    return cast(PlanGraph | None, _PLAN.restore(copy.deepcopy(data)))


def _validate_run_reference(reference: Any) -> None:
    if (
        not isinstance(reference, dict)
        or reference.get("backend") != "langgraph"
        or type(reference.get("schema_version")) is not int
        or reference["schema_version"] != 1
    ):
        raise ValueError("任务检查点版本不受支持，需要显式迁移后恢复")
    thread_id = reference.get("thread_id")
    if not isinstance(thread_id, str) or re.fullmatch(r"agent:[0-9a-f]{64}", thread_id) is None:
        raise ValueError("任务检查点引用无效，需要显式迁移后恢复")


def run_checkpoint_thread(run: Any, plan: Any, *, parallel: bool) -> str:
    """Version accepted plan revisions within the immutable tenant/user/run identity."""
    previous = run.metadata.get("checkpoint")
    if previous is not None:
        _validate_run_reference(previous)
    tenant_id = str(
        (run.metadata.get("task_context") or {}).get("tenant_id")
        or (run.metadata.get("runtime_context") or {}).get("tenant_id")
        or ""
    )
    identity = {
        "schema_version": 1,
        "tenant_id": tenant_id,
        "user_id": run.user_id,
        "run_id": run.run_id,
        "plan_sha256": plan_fingerprint(plan),
        "parallel": parallel,
    }
    encoded = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "agent:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
