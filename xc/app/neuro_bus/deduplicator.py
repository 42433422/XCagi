"""按业务键去重。单调时钟驱动到期，只有持有处理权的事件可回写或释放。"""

import time
from threading import RLock
from typing import Any

from xcagi_core import EventClaims

from app.neuro_bus.events.events_base import NeuroEvent


class EventDeduplicator:
    def __init__(
        self, ttl_seconds: float = 60.0, max_entries: int = 10000, cleanup_interval: float = 30.0
    ):
        # cleanup_interval remains accepted. Rust expires claims from the oldest end on access.
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._claims = EventClaims(ttl_seconds, max_entries)
        self._lock = RLock()

    def is_duplicate(self, event: NeuroEvent) -> bool:
        key = event.get_dedup_key()
        with self._lock:
            return self._claims.contains(time.monotonic(), key)

    def mark_processing(self, event: NeuroEvent) -> bool:
        key = event.get_dedup_key()
        with self._lock:
            return self._claims.acquire(time.monotonic(), key, event.metadata.event_id)

    def mark_processed(self, event: NeuroEvent, result: Any | None = None):
        key = event.get_dedup_key()
        with self._lock:
            self._claims.finish(time.monotonic(), key, event.metadata.event_id, result)

    def get_result(self, event: NeuroEvent) -> Any | None:
        key = event.get_dedup_key()
        with self._lock:
            return self._claims.result(time.monotonic(), key)

    def remove(self, event: NeuroEvent):
        key = event.get_dedup_key()
        with self._lock:
            self._claims.remove(key, event.metadata.event_id)

    def get_stats(self) -> dict:
        with self._lock:
            total, processed = self._claims.counts(time.monotonic())
        return {
            "total_entries": total,
            "processing": total - processed,
            "processed": processed,
            "ttl_seconds": self._ttl,
            "max_entries": self._max_entries,
        }


class NeuroBusDeduplicator:
    """
    NeuroBus 去重包装器

    为 NeuroBus 提供去重功能
    """

    def __init__(self, ttl_seconds: float = 60.0):
        self._dedup = EventDeduplicator(ttl_seconds=ttl_seconds)

    def check_and_acquire(self, event: NeuroEvent) -> bool:
        """
        检查并获取处理权

        Returns:
            True: 可以处理（非重复）
            False: 重复事件，应跳过
        """
        return self._dedup.mark_processing(event)

    def release(self, event: NeuroEvent, result: Any | None = None):
        """释放事件并记录结果"""
        self._dedup.mark_processed(event, result)

    def is_duplicate(self, event: NeuroEvent) -> bool:
        """检查是否为重复"""
        return self._dedup.is_duplicate(event)

    def get_cached_result(self, event: NeuroEvent) -> Any | None:
        """获取缓存结果"""
        return self._dedup.get_result(event)


_neuro_bus_deduplicator: NeuroBusDeduplicator | None = None


def get_deduplicator() -> NeuroBusDeduplicator:
    """NeuroBus 初始化器使用的单例。"""
    global _neuro_bus_deduplicator
    if _neuro_bus_deduplicator is None:
        _neuro_bus_deduplicator = NeuroBusDeduplicator()
    return _neuro_bus_deduplicator
