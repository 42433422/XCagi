"""Governed Persy memory graph projection and mutation mixin."""

from __future__ import annotations

import threading
from functools import cache
from typing import TYPE_CHECKING, Any, cast

from xcagi_core import memory_graph

from app.application.dataset_rag_app_service import (
    DATASET_READ_PERMISSION,
    DATASET_WRITE_PERMISSION,
    DatasetAccessContext,
)
from app.application.persy_memory_utils import (
    _VISIBLE_MEMORY_STATUSES,
    PERSY_MEMORY_ACTIVE,
    _entity_node_id,
    _memory_access,
    _memory_owners,
    _personal_preference,
    _public_memory_record,
    _truncate,
)
from app.application.user_memory.relation_retrieval import entity_identity
from app.domain.shared_services.user_memory_service import UserMemoryService


def _graph_entities(row, identify):
    value = row.get("value")
    entities = value.get("entities") if isinstance(value, dict) else None
    if not isinstance(entities, list):
        return
    scope = str(row.get("scope") or "")
    for entity in entities[:6]:
        if not isinstance(entity, dict) or not (name := str(entity.get("name") or "").strip()):
            continue
        kind = str(entity.get("type") or "concept")
        identity = entity_identity(entity.get("entity_id"), name.casefold())
        node_id = identify(kind, f"{scope}:{identity}")
        yield node_id, name, _truncate(name, 28), kind, str(entity.get("role") or "related")


def _graph_rows(records):
    identify = cache(_entity_node_id)  # Never share identities between requests.
    for row in records:
        strength = float(row.get("strength") or 0.0)
        node_id = f"memory:{row.get('memory_id') or ''}"
        node = {
            "id": node_id,
            "label": _truncate(row.get("statement") or "记忆", 38),
            "type": "memory",
            "summary": str(row.get("statement") or ""),
            "size": 24 + round(strength * 12),
            "strength": strength,
        }
        kind = str(row.get("memory_type") or "episodic")
        active = row["status"] == PERSY_MEMORY_ACTIVE
        yield row, node, node_id, kind, _graph_entities(row, identify), active


class PersyMemoryGraphMixin:
    _lock: threading.RLock

    if TYPE_CHECKING:

        @property
        def memory_service(self) -> UserMemoryService: ...
        def list_memories(
            self,
            *,
            access_context: DatasetAccessContext | dict[str, Any] | None,
            status: str = "",
            memory_type: str = "",
            limit: int = 200,
            revalidate_erp: bool = True,
        ) -> dict[str, Any]: ...

    def graph(
        self,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None,
        limit: int = 80,
    ) -> dict[str, Any]:
        access = _memory_access(access_context, DATASET_READ_PERMISSION)
        if isinstance(access, dict):
            return {**access, "nodes": [], "edges": [], "stats": {}}
        bounded = max(1, min(int(limit or 80), 160))
        # List and graph use the same active/strength ordering. Do not
        # revalidate 1,000 ERP source rows just to display 80 graph nodes.
        listed = self.list_memories(access_context=access, limit=bounded)
        records = [
            row
            for row in listed.get("memories", [])
            if isinstance(row, dict) and row.get("status") in _VISIBLE_MEMORY_STATUSES
        ]
        records.sort(
            key=lambda r: (r["status"] != PERSY_MEMORY_ACTIVE, -float(r.get("strength") or 0))
        )
        return memory_graph(_graph_rows(records[:bounded]))

    def mutate(
        self,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None,
        memory_id: str,
        action: str,
        patch: dict[str, Any] | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        access = _memory_access(access_context, DATASET_WRITE_PERMISSION)
        if isinstance(access, dict):
            return access
        target_id = str(memory_id or "").strip()
        if not target_id:
            return {
                "success": False,
                "message": "memory_id is required",
                "error_code": "persy_memory_id_required",
            }
        with self._lock:
            owner = self._find_memory_owner(access, target_id)
            if owner is None:
                return {
                    "success": False,
                    "message": "memory not found",
                    "error_code": "persy_memory_not_found",
                }
            scope_name, owner_id = owner
            normalized_action = str(action or "").strip().lower()
            if scope_name == "global_preference" and normalized_action in {"confirm", "correct"}:
                current = next(
                    row
                    for row in self.memory_service.list_memories(owner_id)
                    if row.get("memory_id") == target_id
                )
                if not _personal_preference({**current, **(patch or {})}):
                    return {
                        "success": False,
                        "error_code": "global_preference_only",
                        "message": "跨企业共享仅适用于明确声明的个人偏好",
                    }
            if normalized_action in {"confirm", "correct"}:
                # Confirming a pending ERP claim is a new trust decision. A
                # source may change or lose permission before the user confirms,
                # even when no invalidation event was ever delivered.
                from app.application.enterprise_cognition.memory_reference import (
                    revalidate_erp_memory,
                )
                from app.domain.user_memory.policy import is_erp_bound_memory

                original = next(
                    row
                    for row in self.memory_service.list_memories(owner_id)
                    if row.get("memory_id") == target_id
                )
                if is_erp_bound_memory(original):
                    if normalized_action == "correct" or patch:
                        return {
                            "success": False,
                            "error_code": "persy_erp_fact_immutable_source",
                            "message": "ERP 字段只能从权威来源重新捕获，不可手工改写",
                        }
                    checked, _ = revalidate_erp_memory(original, access)
                    if checked is None:
                        return {
                            "success": False,
                            "error_code": "persy_erp_fact_source_changed",
                            "message": "ERP 来源已变更、撤销或不可访问，请重新核验",
                        }
            if normalized_action == "confirm":
                result = self.memory_service.confirm_memory_candidate(
                    owner_id,
                    target_id,
                    correction=dict(patch or {}),
                )
            elif normalized_action == "reject":
                result = self.memory_service.reject_memory_candidate(
                    owner_id,
                    target_id,
                    reason=reason,
                )
            elif normalized_action == "delete":
                result = self.memory_service.delete_memory(owner_id, target_id, reason=reason)
            elif normalized_action == "correct":
                data = dict(patch or {})
                result = self.memory_service.correct_memory(
                    owner_id,
                    target_id,
                    key=data.get("key"),
                    value=data.get("value"),
                    reason=reason,
                )
            else:
                return {
                    "success": False,
                    "message": f"unsupported memory action: {normalized_action}",
                    "error_code": "persy_memory_action_invalid",
                }
        memory = result.get("memory") if isinstance(result, dict) else None
        if isinstance(memory, dict):
            from app.application.enterprise_cognition.memory_reference import (
                sanitize_erp_memory_view,
            )

            public = _public_memory_record(memory, scope_name)
            # Cleanup remains authorized independently of the ERP source read.
            # Recheck the source at the response boundary, including retries.
            result = {**result, "memory": sanitize_erp_memory_view(public, access)}
        return cast("dict[str, Any]", result)

    def _find_memory_owner(
        self,
        access: DatasetAccessContext,
        memory_id: str,
    ) -> tuple[str, str] | None:
        for scope_name, owner_id in _memory_owners(access):
            records = self.memory_service.list_memories(owner_id)
            if any(str(record.get("memory_id") or "") == memory_id for record in records):
                return scope_name, owner_id
        return None
