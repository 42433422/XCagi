"""Health probe registration and execution mixin."""

from __future__ import annotations

import asyncio
import importlib
import logging
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from xcagi_core import bus_health, feedback_health_reasons

from app.neuro_bus.health_monitor_types import HealthCheckResult, HealthStatus
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

logger = logging.getLogger("app.neuro_bus.health_monitor")


def _get_neuro_bus():
    """Resolve through the compatibility facade so existing patches stay effective."""
    facade = importlib.import_module("app.neuro_bus.health_monitor")
    return facade.get_neuro_bus()


class HealthCheckMixin:
    if TYPE_CHECKING:
        _checks: dict[str, Callable[[], HealthCheckResult]]
        _last_results: dict[str, HealthCheckResult]
        _metrics_history: dict[str, deque]

        def _evaluate_alert(self, result: HealthCheckResult) -> None: ...

        async def run_remediation_closed_loop(self, result: HealthCheckResult) -> Any: ...

    def _register_default_checks(self):
        """注册默认健康检查"""
        self.register_check("neuro_bus", self._check_neuro_bus)
        self.register_check("event_queue", self._check_event_queue)
        self.register_check("memory", self._check_memory)

    # ========== 健康检查注册 ==========

    def register_check(self, name: str, check_fn: Callable[[], HealthCheckResult]):
        """注册健康检查"""
        self._checks[name] = check_fn
        self._metrics_history[name] = deque(maxlen=100)
        logger.info("[HealthMonitor] 注册检查: %s", name)

    def unregister_check(self, name: str):
        """注销健康检查"""
        if name in self._checks:
            del self._checks[name]
            self._last_results.pop(name, None)
            del self._metrics_history[name]

    # ========== 健康检查实现 ==========

    def _check_neuro_bus(self) -> HealthCheckResult:
        return self._bus_probe("neuro_bus")

    def _check_event_queue(self) -> HealthCheckResult:
        return self._bus_probe("event_queue")

    def _bus_probe(self, component: str) -> HealthCheckResult:
        started = time.perf_counter()
        try:
            stats = _get_neuro_bus().get_stats()
            drops = None
            if component == "event_queue":
                total = int(stats.get("dropped", 0) or 0)
                # Older buses expose only a cumulative count.
                recent = int(stats.get("dropped_recent", total) or 0)
                drops = (recent, total)
            latency_ms = (time.perf_counter() - started) * 1000
            issue = bus_health(stats, drops)
            details = (
                stats
                if drops is None
                else {
                    "queue_size": stats.get("queue_size", 0),
                    "dropped": drops[1],
                    "dropped_recent": drops[0],
                    "dropped_reasons": stats.get("dropped_reasons", {}),
                }
            )
            if issue is None:
                status = HealthStatus.HEALTHY
                message = (
                    "NeuroBus 运行正常" if drops is None else f"队列正常: {details['queue_size']}"
                )
            else:
                status, message = HealthStatus(issue[0]), issue[1]
            return HealthCheckResult(component, status, message, latency_ms, details)
        except RECOVERABLE_ERRORS as exc:
            return HealthCheckResult(
                component,
                HealthStatus.UNHEALTHY,
                f"检查失败: {exc}",
                (time.perf_counter() - started) * 1000,
                {"error": str(exc)} if component == "neuro_bus" else {},
            )

    def _check_feedback_consumers(self) -> HealthCheckResult:
        """Detect a stalled observer from successful ticks, not event silence."""
        started = time.perf_counter()
        from app.application.agent_orchestrator.task_dispatcher import agent_feedback_status

        snapshot = agent_feedback_status()
        feedback = snapshot.get("feedback")
        feedback = feedback if isinstance(feedback, dict) else {}
        completed = float(feedback.get("completed_at") or 0)
        age = max(0, time.time() - completed) if completed else None
        reasons = feedback_health_reasons(feedback, bool(snapshot.get("running")), age)
        return HealthCheckResult(
            component="observation_feedback",
            status=HealthStatus.DEGRADED if reasons else HealthStatus.HEALTHY,
            message=", ".join(reasons) if reasons else "feedback consumers observed",
            latency_ms=(time.perf_counter() - started) * 1000,
            details={"reasons": reasons, "last_completed_age_seconds": age, **feedback},
        )

    def _check_memory(self) -> HealthCheckResult:
        """检查内存使用"""
        t0 = time.perf_counter()

        try:
            import psutil

            process = psutil.Process()
            memory_mb = process.memory_info().rss / 1024 / 1024

            latency_ms = (time.perf_counter() - t0) * 1000

            if memory_mb > 1024:  # 1GB
                status = HealthStatus.DEGRADED
                message = f"内存使用较高: {memory_mb:.1f}MB"
            else:
                status = HealthStatus.HEALTHY
                message = f"内存使用正常: {memory_mb:.1f}MB"

            return HealthCheckResult(
                component="memory",
                status=status,
                message=message,
                latency_ms=latency_ms,
                details={"memory_mb": memory_mb},
            )

        except ImportError:
            return HealthCheckResult(
                component="memory",
                status=HealthStatus.UNKNOWN,
                message="无法检查（psutil 未安装）",
                latency_ms=(time.perf_counter() - t0) * 1000,
            )
        except RECOVERABLE_ERRORS as e:
            return HealthCheckResult(
                component="memory",
                status=HealthStatus.UNHEALTHY,
                message=f"检查失败: {str(e)}",
                latency_ms=(time.perf_counter() - t0) * 1000,
            )

    # ========== 检查执行 ==========

    async def run_check(self, name: str) -> HealthCheckResult | None:
        """运行单个检查"""
        check_fn = self._checks.get(name)
        if not check_fn:
            return None

        try:
            # 支持异步和同步检查
            try:
                if asyncio.iscoroutinefunction(check_fn):
                    result = await check_fn()
                else:
                    result = check_fn()
            except BOUNDARY_ERRORS as e:
                logger.error("[HealthMonitor] 检查失败 %s: %s", name, e)
                return None

            self._last_results[name] = result
            self._metrics_history[name].append(result)

            # 检查是否需要告警
            self._evaluate_alert(result)

            # 自动驱动闭环：对所有结果调用闭环方法，使其自动处理非健康结果
            # （执行已注册的修复处理器、强制后置条件复查、写接收单），并在健康时解除未决 incident。
            # 后置条件复查复用 `_run_postcondition_check`，绝不在此递归调用 run_check。
            await self.run_remediation_closed_loop(result)

            return cast("HealthCheckResult | None", result)

        except RECOVERABLE_ERRORS as e:
            logger.error("[HealthMonitor] 检查失败 %s: %s", name, e)
            return None

    async def run_all_checks(self) -> dict[str, HealthCheckResult]:
        """运行所有检查"""
        results = {}

        for name in self._checks:
            result = await self.run_check(name)
            if result:
                results[name] = result

        return results
