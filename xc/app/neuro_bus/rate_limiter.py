"""NeuroBus 配置和时钟适配。令牌、扣减顺序和运行指标由 XCAGI 内核持有。"""

import logging
import time
from dataclasses import dataclass, replace
from threading import Lock

from xcagi_core import Bucket, EventRates

from app.neuro_bus import deprecated_sliding_window as _compat
from app.neuro_bus.events.events_base import EventPriority, NeuroEvent
from app.neuro_bus.rate_limiter_facade import NeuroRateLimiterMixin

logger = logging.getLogger(__name__)
SlidingWindowCounter = _compat.SlidingWindowCounter


@dataclass
class RateLimitConfig:
    """限流配置"""

    requests_per_second: float = 10.0
    burst_size: int = 20
    window_size: float = 1.0  # 秒
    dynamic_adjust: bool = True

    def to_snapshot(self) -> dict:
        """生成不可变快照，用于 metrics 上报配置变更。"""
        return vars(self).copy()

    def limit(self):
        return float(self.burst_size), float(self.requests_per_second)


def _metrics(values):
    keys = ("capacity", "refill_rate", "available_tokens", "allowed", "rejected", "wait_time_avg")
    return dict(zip(keys, values, strict=True))


class TokenBucket:
    def __init__(self, capacity: float, refill_rate: float, *, initial_tokens: float | None = None):
        self._lock = Lock()
        self._bucket = Bucket(time.monotonic(), (capacity, refill_rate), initial_tokens)

    @property
    def capacity(self) -> float:
        return self._bucket.capacity

    @property
    def refill_rate(self) -> float:
        return self._bucket.refill_rate

    def acquire(self, tokens: int = 1) -> bool:
        return self.try_acquire(tokens) <= 0

    def try_acquire(self, tokens: int = 1) -> float:
        with self._lock:
            return self._bucket.take(time.monotonic(), tokens)

    def drain(self) -> None:
        with self._lock:
            self._bucket.drain(time.monotonic())

    def get_available_tokens(self) -> float:
        with self._lock:
            return self.get_available_tokens_unlocked()

    def get_available_tokens_unlocked(self) -> float:
        return self._bucket.available(time.monotonic())

    def change_capacity(self, new_capacity: float) -> None:
        with self._lock:
            self._bucket.change(time.monotonic(), (new_capacity, self.refill_rate))

    def change_refill_rate(self, new_rate: float) -> None:
        with self._lock:
            self._bucket.change(time.monotonic(), (self.capacity, new_rate))

    def get_stats(self) -> dict:
        with self._lock:
            return _metrics(self._bucket.metrics(time.monotonic()))


class DynamicRateLimiter:
    def __init__(
        self, default_config: RateLimitConfig | None = None, priority_whitelist: list | None = None
    ):
        self._default_config = default_config or RateLimitConfig()
        self._priority_whitelist = priority_whitelist or [
            EventPriority.CRITICAL,
            EventPriority.HIGH,
        ]
        self._rates = EventRates(time.monotonic(), self._default_config.limit())
        self._lock = Lock()

    def set_domain_limit(self, domain: str, config: RateLimitConfig):
        with self._lock:
            self._rates.configure(time.monotonic(), True, domain, config.limit())

    def set_event_limit(self, event_type: str, config: RateLimitConfig):
        with self._lock:
            self._rates.configure(time.monotonic(), False, event_type, config.limit())

    def _change(self, **kwargs):
        with self._lock:
            config = replace(self._default_config, **kwargs)
            self._rates.change(time.monotonic(), config.limit())
            self._default_config = config

    def change_limit_for_period(self, new_rps: float) -> None:
        self._change(requests_per_second=new_rps)

    def change_burst_size(self, new_burst: int) -> None:
        self._change(burst_size=new_burst)

    def allow(self, event: NeuroEvent) -> bool:
        return self.try_allow(event)[0]

    def try_allow(self, event: NeuroEvent) -> tuple[bool, float]:
        if event.priority in self._priority_whitelist:
            return True, 0.0
        domain, kind = event.metadata.domain or "", event.event_type
        with self._lock:
            stage, wait = self._rates.admit(time.monotonic(), domain, kind)
        if stage:
            logger.warning(
                "Rate limit exceeded [%s]: wait=%.4fs", ("", "global", domain, kind)[stage], wait
            )
        return stage == 0, wait

    def drain_domain(self, domain: str) -> None:
        with self._lock:
            self._rates.drain(time.monotonic(), True, domain)

    def drain_event(self, event_type: str) -> None:
        with self._lock:
            self._rates.drain(time.monotonic(), False, event_type)

    def get_stats(self) -> dict:
        with self._lock:
            allowed, totals, domains, events = self._rates.snapshot(time.monotonic())
            config = self._default_config.to_snapshot()
        stats = _metrics(totals)
        count = stats["allowed"] + stats["rejected"]
        domain_stats = {name: _metrics(metrics) for name, metrics in domains}
        event_stats = {name: _metrics(metrics) for name, metrics in events}
        return {
            "allowed": allowed,
            "rejected": count - allowed,
            "global_count": count,
            "available_tokens": stats["available_tokens"],
            "wait_time_avg": stats["wait_time_avg"],
            "config_snapshot": config,
            "domains": list(domain_stats),
            "event_types": list(event_stats),
            "domain_stats": domain_stats,
            "event_stats": event_stats,
        }


class NeuroRateLimiter(NeuroRateLimiterMixin):
    """NeuroBus-specific dynamic limiter with domain defaults."""

    DYNAMIC_LIMITER_CLASS = DynamicRateLimiter
    DOMAIN_LIMITS = {
        "intent": RateLimitConfig(
            requests_per_second=50.0,  # 意图识别高频
            burst_size=100,
        ),
        "payment": RateLimitConfig(
            requests_per_second=5.0,  # 支付保守
            burst_size=10,
        ),
        "wechat": RateLimitConfig(
            requests_per_second=30.0,  # 微信中等
            burst_size=50,
        ),
        "default": RateLimitConfig(
            requests_per_second=20.0,
            burst_size=40,
        ),
    }
