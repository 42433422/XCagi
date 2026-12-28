"""NeuroBus 熔断器。宿主负责锁、时钟和回调，原生核心负责状态和滑动窗口。"""

import importlib
import logging
import time
from collections.abc import Callable
from threading import RLock
from typing import TYPE_CHECKING

from xcagi_core import BreakerState

from app.neuro_bus.circuit_breaker_execution import CircuitBreakerExecutionMixin
from app.neuro_bus.circuit_breaker_primitives import (
    CircuitBreakerConfig,
    CircuitState,
    RollingWindowCounter,
)
from app.neuro_bus.circuit_breaker_primitives import (
    CircuitBreakerOpen as CircuitBreakerOpen,
)
from app.utils.operational_errors import BOUNDARY_ERRORS

logger = logging.getLogger(__name__)


_STATES = (CircuitState.CLOSED, CircuitState.OPEN, CircuitState.HALF_OPEN)


class CircuitBreaker(CircuitBreakerExecutionMixin, BreakerState):
    """支持连续失败、窗口失败率、慢调用率和半开试探的熔断器。"""

    def __init__(
        self,
        name: str,
        config: CircuitBreakerConfig | None = None,
    ):
        self._name = name
        self._config = config or CircuitBreakerConfig()

        self._window = RollingWindowCounter(
            window_size_seconds=self._config.window_size_seconds,
            bucket_size_seconds=self._config.bucket_size_seconds,
        )
        # 半开状态独立的窗口（避免与 CLOSED 窗口污染）
        self._half_open_window = RollingWindowCounter(
            window_size_seconds=self._config.timeout_seconds,
            bucket_size_seconds=max(0.1, self._config.timeout_seconds / 10.0),
        )

        # ── 并发执行计数 ──
        self._concurrent_executions = 0

        # ── 拒绝/fallback 计数 ──
        self._rejected_count = 0
        self._fallback_success_count = 0
        self._fallback_failure_count = 0

        # ── 状态转换回调 ──
        self._state_change_callbacks: list[Callable[[CircuitState, CircuitState, dict], None]] = []

        self._lock = RLock()

        logger.info("CircuitBreaker [%s] initialized", name)

    @property
    def _state(self) -> CircuitState:
        return _STATES[self._phase]

    @_state.setter
    def _state(self, state: CircuitState) -> None:
        self._phase = _STATES.index(state)

    @property
    def state(self) -> CircuitState:
        """当前状态"""
        with self._lock:
            return self._state

    def on_state_change(self, callback: Callable[[CircuitState, CircuitState, dict], None]) -> None:
        """
        注册状态转换回调。

        回调签名：callback(old_state, new_state, context_dict)
        回调异常不影响熔断逻辑（try/except 吞掉）。
        """
        with self._lock:
            self._state_change_callbacks.append(callback)

    def _transition_to(
        self,
        new_state: CircuitState,
        context: dict | None = None,
    ) -> None:
        """
        状态转换（线程安全，调用方需持有 _lock 或确保单线程上下文）。

        Args:
            new_state: 目标状态
            context: 转换上下文（传给回调）
        """
        old_state = self._state
        if old_state == new_state:
            return
        self._transition(
            _STATES.index(new_state), time.monotonic() if new_state is CircuitState.OPEN else None
        )
        if new_state is CircuitState.HALF_OPEN:
            self._half_open_window.reset()
        ctx = context or {}
        logger.info(
            "Circuit [%s] transition: %s -> %s (ctx=%s)",
            self._name,
            old_state.value,
            new_state.value,
            ctx,
        )
        # 触发回调（异常不影响熔断逻辑）
        for callback in self._state_change_callbacks:
            try:
                callback(old_state, new_state, ctx)
            except BOUNDARY_ERRORS as e:
                logger.warning("Circuit [%s] state change callback failed: %s", self._name, e)

    def can_execute(self) -> bool:
        """超过恢复期时允许首次探测，首次不占半开配额。"""
        with self._lock:
            if self._closed:
                return True
            cfg = self._config
            elapsed = None
            if (
                self._state is CircuitState.OPEN
                and cfg.automatic_transition_from_open_to_half_open
                and self._last_failure_time is not None
            ):
                elapsed = time.monotonic() - self._last_failure_time
            allowed = self._admit(cfg.half_open_max_calls, cfg.timeout_seconds, elapsed)
            if allowed is not None:
                return allowed
            self._transition_to(
                CircuitState.HALF_OPEN, {"reason": "timeout_elapsed", "elapsed": elapsed}
            )
            return True

    def record_success(self) -> None:
        with self._lock:
            self._window.record_success()
            if self._half_open:
                self._half_open_window.record_success()
            if self._success(self._config.success_threshold):
                self._transition_to(CircuitState.CLOSED, {"reason": "half_open_success_threshold"})

    def record_failure(self) -> None:
        with self._lock:
            reason = self._failure(self._config.failure_threshold)
            self._window.record_failure()
            if self._half_open:
                self._half_open_window.record_failure()
            if reason is None:
                return
            context: dict = {"reason": reason}
            if reason == "window":
                alarm = self._window.alarm(self._config)
                if alarm is None:
                    return
                rate, value, total = alarm
                context = {"reason": f"{rate}_threshold", rate: value, "total": total}
            elif reason == "consecutive_failure_threshold":
                context["failure_count"] = self._failure_count
            logger.warning("Circuit [%s] OPEN: %s", self._name, context)
            self._transition_to(CircuitState.OPEN, context)

    def record_slow_call(self) -> None:
        with self._lock:
            self._window.record_slow_call()
            if self._half_open:
                self._half_open_window.record_slow_call()

    def _snapshot(self, *, legacy: bool) -> dict:
        with self._lock:
            stats = self._window.get_stats()
            data: dict = {"name": self._name, "state": self._state.value}
            if legacy:
                data.update(
                    failure_count=self._failure_count,
                    success_count=self._success_count,
                    half_open_calls=self._half_open_calls,
                    last_failure=self._last_failure_time,
                )
            data.update(
                failure_rate=stats["failure_rate"],
                slow_call_rate=stats["slow_call_rate"],
                total_calls=stats["total"],
                successful_calls=stats["success"],
                failed_calls=stats["failure"] + stats["timeout"],
                slow_calls=stats["slow_call"],
                rejected_calls=self._rejected_count,
                fallback_calls=self._fallback_success_count + self._fallback_failure_count,
            )
            if not legacy:
                data.update(
                    fallback_success=self._fallback_success_count,
                    fallback_failure=self._fallback_failure_count,
                )
            data["concurrent_executions"] = self._concurrent_executions
            return data

    def get_metrics(self) -> dict:
        return self._snapshot(legacy=False)

    def get_stats(self) -> dict:
        return self._snapshot(legacy=True)


_manager_module = importlib.import_module("app.neuro_bus.circuit_breaker_manager")
if TYPE_CHECKING:
    from app.neuro_bus.circuit_breaker_manager import NeuroCircuitBreakerManager
else:
    NeuroCircuitBreakerManager = _manager_module.NeuroCircuitBreakerManager


_neuro_circuit_manager: NeuroCircuitBreakerManager | None = None


def get_circuit_breaker() -> NeuroCircuitBreakerManager:
    """NeuroBus 初始化器使用的单例。"""
    global _neuro_circuit_manager
    if _neuro_circuit_manager is None:
        _neuro_circuit_manager = NeuroCircuitBreakerManager()
    return _neuro_circuit_manager
