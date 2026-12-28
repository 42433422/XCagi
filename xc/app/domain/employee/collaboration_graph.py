"""员工协作依赖图值对象。

把 ``collaboration.depends_on`` 建模为有向图，提供：
- 拓扑排序（上游依赖先于下游，root 排在最后）
- 环检测（避免相互依赖导致死循环）

仅做纯图算法，不触碰任何 I/O；具体加载由应用层 orchestrator 注入 edges。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from xcagi_core import EmployeeGraph


@dataclass
class CollaborationGraph:
    # employee_id -> 它依赖（需先执行）的 employee_id 列表
    edges: dict[str, list[str]] = field(default_factory=dict)
    _rejected_self_references: set[str] = field(default_factory=set, init=False, repr=False)

    def add(self, employee_id: str, depends_on: list[str]) -> None:
        eid = str(employee_id or "").strip()
        if not eid:
            return
        deps = [str(d).strip() for d in (depends_on or []) if str(d).strip()]
        # Preserve the public normalized edges and retain invalid input for admission.
        self._rejected_self_references.discard(eid)
        if eid in deps:
            self._rejected_self_references.add(eid)
        self.edges[eid] = list(dict.fromkeys(dep for dep in deps if dep != eid))

    def _snapshot(self) -> EmployeeGraph:
        # Public edges are mutable. Compile one request at a time without a stale cache.
        return EmployeeGraph(list(self.edges.items()), self._rejected_self_references)

    def detect_cycle(self) -> list[str] | None:
        return self._snapshot().cycle(None)

    def execution_cycle(self, root: str) -> list[str] | None:
        root = str(root or "").strip()
        return self._snapshot().cycle(root) if root else None

    def execution_order(self, root: str) -> list[str]:
        root = str(root or "").strip()
        return self._snapshot().order(root) if root else []

    def context_plan(self, root: str) -> tuple[list[tuple[str, list[str]]], list[list[str]] | None]:
        root = str(root or "").strip()
        return self._snapshot().context(root) if root else ([], None)


__all__ = ["CollaborationGraph"]
