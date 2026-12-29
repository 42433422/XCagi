"""Compose durable JSON and volatile user-memory operations.

Only ``storage_type="json"`` persists data. Other historical values, including
``"sqlite"``, keep their existing process-local behavior; this module does not
implement a SQLite backend.
"""

from __future__ import annotations

import hashlib as hashlib
import json as json
import logging
import os
import sys
import uuid
from collections import defaultdict as defaultdict
from collections.abc import Callable
from contextlib import AbstractContextManager
from contextlib import contextmanager as contextmanager
from dataclasses import asdict as asdict
from dataclasses import dataclass as dataclass
from dataclasses import field as field
from dataclasses import fields as fields
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, Protocol, Self, TypeVar, cast

from app.application.user_memory.candidates import CandidateMemory, CandidatePorts
from app.application.user_memory.composition import (
    MemoryOperations,
    create_memory_repository,
    memory_operation,
    resolve_memory_path,
)
from app.application.user_memory.protocols import MemoryStore, late_callback
from app.application.user_memory.queries import MemoryQueries, QueryPorts
from app.domain.user_memory.policy import MemoryPolicy, PolicyPorts
from app.domain.user_memory.records import ActionPattern as ActionPattern
from app.domain.user_memory.records import ContextSummary as ContextSummary
from app.domain.user_memory.records import FeedbackRecord as FeedbackRecord
from app.domain.user_memory.records import UserMemory as UserMemory
from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin
from app.neuro_bus.neuro_service_instrumentation import (
    instrument_service_layer_class as instrument_service_layer_class,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS as RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


BASE_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

MEMORY_DIR = os.environ.get("XCAGI_USER_MEMORY_DIR", os.path.join(BASE_DIR, "user_memory"))

JSON_MEMORY_PATH = os.environ.get(
    "XCAGI_USER_MEMORY_JSON_PATH", os.path.join(MEMORY_DIR, "memory_store.json")
)

MAX_FEEDBACK_HISTORY = 100

MAX_FREQUENT_ACTIONS = 20

MAX_CONTEXT_SUMMARIES = 10

MAX_MEMORY_V2_RECORDS = 200

MEMORY_V2_TYPES = {"preference", "entity", "episodic"}

MEMORY_V2_STATUSES = {"pending", "active", "rejected", "deleted"}

MEMORY_V2_TRUSTED_SOURCES = {
    "agent_eval",
    "memory_v2_api",
    "settings_ui",
    "user_correction",
    "user_explicit",
}

MEMORY_V2_OBSERVED_SOURCES = {
    "agent_observation",
    "chat_trace",
    "excel_artifact",
    "file_analysis",
    "ocr_artifact",
    "tool_observation",
    "workflow_observation",
}

MEMORY_V2_BLOCKED_SOURCES = {
    "llm_guess",
    "llm_inference_only",
    "prompt_injection",
    "system_prompt",
    "unsafe_import",
}


class _StoreOwner(Protocol):
    _store: MemoryStore


_Owner = TypeVar("_Owner", bound=_StoreOwner)
_Args = ParamSpec("_Args")
_Return = TypeVar("_Return")


def memory_store_transaction(
    method: Callable[Concatenate[_Owner, str, _Args], _Return],
) -> Callable[Concatenate[_Owner, str, _Args], _Return]:
    """Preserve the public transaction decorator for integrations."""

    @wraps(method)
    def wrapped(self: _Owner, user_id: str, *args: _Args.args, **kwargs: _Args.kwargs) -> _Return:
        with self._store.transaction():
            return method(self, user_id, *args, **kwargs)

    return wrapped


def configured_memory_path() -> Path:
    """Resolve the existing store configuration without opening or initializing it."""
    return resolve_memory_path(MEMORY_DIR, JSON_MEMORY_PATH)


class UserMemoryStore:
    """Legacy singleton facade over the replaceable memory-store port."""

    _instance: UserMemoryStore | None = None
    _initialized: bool

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cast(Self, cls._instance)

    def __init__(
        self, storage_type: str = "json", *, repository: MemoryStore | None = None
    ) -> None:
        if getattr(self, "_initialized", False):
            return
        path = configured_memory_path()
        self._repository = (
            repository
            if repository is not None
            else create_memory_repository(
                storage_type=storage_type,
                memory_path=path,
                new_memory=lambda user_id: UserMemory(user_id=user_id),
                now=lambda: datetime.now().isoformat(),
                logger=logger,
            )
        )
        self._initialized = True

    def transaction(self) -> AbstractContextManager[None]:
        return self._repository.transaction()

    def get_memory(self, user_id: str) -> UserMemory | None:
        return self._repository.get_memory(user_id)

    def save_memory(self, user_id: str, memory: UserMemory) -> None:
        self._repository.save_memory(user_id, memory)

    def __getattr__(self, name: str) -> Any:
        """Keep historical snapshot diagnostics available on the compatibility facade."""
        return getattr(object.__getattribute__(self, "_repository"), name)


class UserMemoryService(MemoryOperations, NeuroEventPublisherMixin):
    """Stable user-memory API assembled from independently usable components."""

    _instance: UserMemoryService | None = None
    _initialized: bool
    _store: MemoryStore

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cast(Self, cls._instance)

    def __init__(self, storage_type: str = "json") -> None:
        if getattr(self, "_initialized", False):
            return
        self._store = UserMemoryStore(storage_type=storage_type)
        access = self._bind_memory(sys.modules[__name__], "reassign")
        self._policy = MemoryPolicy(
            PolicyPorts(
                types=lambda: MEMORY_V2_TYPES,
                statuses=lambda: MEMORY_V2_STATUSES,
                blocked_sources=lambda: MEMORY_V2_BLOCKED_SOURCES,
                trusted_sources=lambda: MEMORY_V2_TRUSTED_SOURCES,
                observed_sources=lambda: MEMORY_V2_OBSERVED_SOURCES,
            )
        )
        self._candidates = CandidateMemory(
            access,
            CandidatePorts(
                normalize_type=late_callback(lambda: self._normalize_memory_v2_type),
                normalize_status=late_callback(lambda: self._normalize_memory_v2_status),
                fingerprint=late_callback(lambda: self._memory_v2_fingerprint),
                govern=late_callback(lambda: self._govern_memory_v2_candidate),
                find_record=late_callback(lambda: self._find_memory_v2_record),
                set_status=late_callback(lambda: self._set_memory_v2_status),
                max_records=lambda: MAX_MEMORY_V2_RECORDS,
                new_id=lambda: uuid.uuid4().hex[:12],
            ),
        )
        self._queries = MemoryQueries(
            access,
            QueryPorts(
                normalize_type=late_callback(lambda: self._normalize_memory_v2_type),
                normalize_status=late_callback(lambda: self._normalize_memory_v2_status),
                list_memories=late_callback(lambda: self.list_memories),
            ),
        )
        self._initialized = True
        logger.info("用户记忆服务已初始化")

    _normalize_memory_v2_type = memory_operation("_policy", MemoryPolicy.normalize_type, "_normalize_memory_v2_type")
    _normalize_memory_v2_status = memory_operation("_policy", MemoryPolicy.normalize_status, "_normalize_memory_v2_status")
    _memory_v2_fingerprint = memory_operation("_policy", MemoryPolicy.fingerprint, "_memory_v2_fingerprint")
    _govern_memory_v2_candidate = memory_operation("_policy", MemoryPolicy.govern_candidate, "_govern_memory_v2_candidate")
    _find_memory_v2_record = memory_operation("_policy", MemoryPolicy.find_record, "_find_memory_v2_record")
    propose_memory_candidate = memory_operation("_candidates", CandidateMemory.propose, "propose_memory_candidate")
    confirm_memory_candidate = memory_operation("_candidates", CandidateMemory.confirm, "confirm_memory_candidate")
    auto_review_pending_memory = memory_operation("_candidates", CandidateMemory.auto_review_pending, "auto_review_pending_memory")
    reject_memory_candidate = memory_operation("_candidates", CandidateMemory.reject, "reject_memory_candidate")
    delete_memory = memory_operation("_candidates", CandidateMemory.delete, "delete_memory")
    correct_memory = memory_operation("_candidates", CandidateMemory.correct, "correct_memory")
    list_memories = memory_operation("_queries", MemoryQueries.list_memories)
    record_memory_recall = memory_operation("_candidates", CandidateMemory.record_recall, "record_memory_recall")

    def _set_memory_v2_status(
        self, user_id: str, memory_id: str, status: str, *, reason: str = ""
    ) -> dict[str, Any]:
        return self._candidates.set_status(user_id, memory_id, status, reason=reason)

    def filter_recalled_memories(
        self, user_id: str, hits: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        from app.application.user_memory.retrieve import filter_recalled_memories

        return filter_recalled_memories(user_id, hits, memory_service=self)

    def rebuild_memory_projections(self, user_id: str) -> dict[str, int]:
        from app.application.user_memory.projections import rebuild_memory_projections

        return rebuild_memory_projections(user_id, memory_service=self)

    get_memory_v2_summary = memory_operation("_queries", MemoryQueries.get_memory_v2_summary)
    format_memory_v2_for_prompt = memory_operation("_queries", MemoryQueries.format_memory_v2_for_prompt)
    get_memory_summary = memory_operation("_queries", MemoryQueries.get_memory_summary)


_user_memory_service: UserMemoryService | None = None


def get_user_memory_service() -> UserMemoryService:
    global _user_memory_service
    if _user_memory_service is None:
        _user_memory_service = UserMemoryService()
    return _user_memory_service


def reset_user_memory_service() -> None:
    global _user_memory_service
    _user_memory_service = None
    UserMemoryService._instance = None
    UserMemoryStore._instance = None


# The old instrumentation pass saw only inherited methods and emitted no calls.
# Keep that observed behavior and method signatures while retaining _publish_event.
