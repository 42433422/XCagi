"""State, configuration, rolling counters, and errors for NeuroBus circuit breakers."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from threading import RLock

from xcagi_core import BreakerWindow


class CircuitState(Enum):
    """熔断器状态"""

    CLOSED = "closed"  # 正常，请求通过
    OPEN = "open"  # 熔断，拒绝请求
    HALF_OPEN = "half_open"  # 半开，试探性允许


@dataclass
class CircuitBreakerConfig:
    """熔断器配置（对标 Netflix Hystrix / resilience4j）"""

    # ── 基础配置（向后兼容） ──
    failure_threshold: int = 5  # 触发熔断的连续失败次数（快速熔断后备）
    success_threshold: int = 3  # 半开状态恢复所需成功次数
    timeout_seconds: float = 60.0  # 熔断后尝试恢复的时间
    half_open_max_calls: int = 3  # 半开状态最大试探请求数（向后兼容）

    # ── 滑动窗口失败率统计 ──
    failure_rate_threshold: float = 0.5  # 失败率阈值（50%）
    minimum_number_of_calls: int = 20  # 最小样本量，未达不熔断
    window_size_seconds: float = 10.0  # 滑动窗口大小（秒）
    bucket_size_seconds: float = 1.0  # 桶大小（秒）

    # ── 慢调用熔断 ──
    slow_call_duration_threshold: float = 5.0  # 慢调用阈值（秒）
    slow_call_rate_threshold: float = 0.8  # 慢调用率阈值（80%）

    # ── Fallback 降级 ──
    fallback: Callable | None = None  # 降级函数
    fallback_timeout_seconds: float = 5.0  # fallback 超时（秒）

    # ── 自动转半开 ──
    automatic_transition_from_open_to_half_open: bool = True

    # ── 半开状态改进 ──
    permitted_number_of_calls_in_half_open_state: int = 10  # 半开允许调用数
    minimum_number_of_calls_in_half_open: int = 3  # 半开最小决策样本量


class RollingWindowCounter:
    """按单调时钟维护统计，拒绝不计入总调用次数。"""

    _EVENTS = ("success", "failure", "timeout", "rejection", "slow_call")
    _STATS = ("total", *_EVENTS, "failure_rate", "slow_call_rate")

    def __init__(self, window_size_seconds: float = 10.0, bucket_size_seconds: float = 1.0):
        self._window_size = window_size_seconds
        self._bucket_size = max(0.001, bucket_size_seconds)
        self._num_buckets = max(1, int(window_size_seconds / self._bucket_size))
        self._counter = BreakerWindow(self._window_size, self._bucket_size, self._num_buckets)
        self._lock = RLock()

    @property
    def _buckets(self) -> deque[dict]:
        """按需生成诊断快照，计数只保存在原生窗口中。"""
        with self._lock:
            return deque(
                (
                    {"start": start, **dict(zip(self._EVENTS, counts, strict=True))}
                    for start, counts in self._counter.snapshot()
                ),
                maxlen=self._num_buckets,
            )

    def _record(self, event: int) -> None:
        with self._lock:
            self._counter.record(time.monotonic(), event)

    def record_success(self) -> None:
        self._record(0)

    def record_failure(self) -> None:
        self._record(1)

    def record_timeout(self) -> None:
        self._record(2)

    def record_rejection(self) -> None:
        self._record(3)

    def record_slow_call(self) -> None:
        self._record(4)

    def get_stats(self) -> dict:
        with self._lock:
            return dict(zip(self._STATS, self._counter.stats(time.monotonic()), strict=True))

    def alarm(self, config: CircuitBreakerConfig) -> tuple[str, float, int] | None:
        with self._lock:
            return self._counter.alarm(
                time.monotonic(),
                config.minimum_number_of_calls,
                config.failure_rate_threshold,
                config.slow_call_rate_threshold,
            )

    def reset(self) -> None:
        with self._lock:
            self._counter.reset()


class CircuitBreakerOpen(Exception):
    """熔断器打开异常"""

    pass
