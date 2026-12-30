"""
AI服务域（AIServiceNeuroDomain）

AI服务事件：请求、响应、错误、限流
"""

from typing import Any

from app.neuro_bus.domains.ai_service_domain_handlers import register_ai_service_domain_handlers
from app.neuro_bus.domains.domains_base import BuiltinDomain, DomainChannel
from app.neuro_bus.events.events_base import EventMetadata, EventPriority


class AIServiceNeuroDomain(BuiltinDomain):
    """
    AI服务神经域

    事件：
    - ai.requested
    - ai.completed
    - ai.failed
    - ai.rate_limited
    - ai.model_switched
    """

    domain_name = "ai_service"
    default_channel = DomainChannel.FAST

    def __init__(self, bus=None):
        self._request_count = 0
        self._error_count = 0
        super().__init__(bus)

    def _setup_handlers(self):
        register_ai_service_domain_handlers(self)

    def emit_ai_requested(
        self,
        request_id: str,
        model: str,
        prompt_length: int,
        user_id: str,
    ) -> bool:
        return self.emit(
            "ai.requested",
            priority=EventPriority.HIGH,
            metadata=EventMetadata(correlation_id=request_id),
            payload={
                "request_id": request_id,
                "model": model,
                "prompt_length": prompt_length,
                "user_id": user_id,
            },
        )

    def emit_ai_completed(
        self,
        request_id: str,
        model: str,
        latency_ms: float | None,
        token_count: int,
        *,
        run_id: str = "",
        user_id: str = "",
        provider_id: str = "",
    ) -> bool:
        import hashlib

        identity = hashlib.sha256(f"{run_id}:{request_id}".encode()).hexdigest()
        return self.emit(
            "ai.completed",
            priority=EventPriority.NORMAL,
            metadata=EventMetadata(
                event_id="ai.completed:" + identity,
                correlation_id=request_id,
                dedup_key="ai.completed:" + identity,
            ),
            preserve_queue_identity=True,
            payload={
                "request_id": request_id,
                "run_id": run_id,
                "user_id": user_id,
                "provider_id": provider_id,
                "model": model,
                "latency_ms": latency_ms,
                "token_count": token_count,
            },
        )

    def emit_ai_failed(
        self,
        request_id: str,
        model: str,
        error: str,
        retryable: bool = False,
    ) -> bool:
        return self.emit(
            "ai.failed",
            priority=EventPriority.NORMAL,
            metadata=EventMetadata(correlation_id=request_id),
            payload={
                "request_id": request_id,
                "model": model,
                "error": error,
                "retryable": retryable,
            },
        )

    def get_stats(self) -> dict[str, Any]:
        base = super().get_stats()
        return {
            **base,
            "requests": self._request_count,
            "errors": self._error_count,
            "error_rate": self._error_count / max(self._request_count, 1),
        }


def get_ai_service_domain() -> AIServiceNeuroDomain:
    return AIServiceNeuroDomain.registered()
