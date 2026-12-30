"""
安全域（SafetyNeuroDomain）

安全审计事件：登录异常、权限变更、数据访问
"""

from typing import Any

from app.neuro_bus.domains.domains_base import BuiltinDomain, DomainChannel
from app.neuro_bus.domains.safety_domain_handlers import register_safety_domain_handlers
from app.neuro_bus.events.events_base import EventPriority


class SafetyNeuroDomain(BuiltinDomain):
    """
    安全神经域

    事件：
    - security.login.anomaly
    - security.permission.changed
    - security.data.access
    - security.threat.detected
    - security.audit.log
    """

    domain_name = "safety"
    default_channel = DomainChannel.CRITICAL

    def __init__(self, bus=None):
        self._threat_count = 0
        self._audit_count = 0
        super().__init__(bus)

    def _setup_handlers(self):
        register_safety_domain_handlers(self)

    def emit_login_anomaly(
        self,
        user_id: str,
        anomaly_type: str,
        details: dict[str, Any],
    ) -> bool:
        return self.emit(
            "security.login.anomaly",
            priority=EventPriority.HIGH,
            payload={
                "user_id": user_id,
                "anomaly_type": anomaly_type,
                "details": details,
                "timestamp": __import__("time").time(),
            },
        )

    def emit_permission_changed(
        self,
        user_id: str,
        changed_by: str,
        old_roles: list,
        new_roles: list,
    ) -> bool:
        return self.emit(
            "security.permission.changed",
            priority=EventPriority.HIGH,
            payload={
                "user_id": user_id,
                "changed_by": changed_by,
                "old_roles": old_roles,
                "new_roles": new_roles,
            },
        )

    def emit_threat_detected(
        self,
        threat_type: str,
        severity: str,  # "low", "medium", "high", "critical"
        source: str,
        description: str,
    ) -> bool:
        return self.emit(
            "security.threat.detected",
            priority=EventPriority.CRITICAL,
            payload={
                "threat_type": threat_type,
                "severity": severity,
                "source": source,
                "description": description,
            },
        )

    def emit_audit_log(
        self,
        user_id: str,
        action: str,
        resource: str,
        result: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        return self.emit(
            "security.audit.log",
            priority=EventPriority.NORMAL,
            payload={
                "user_id": user_id,
                "action": action,
                "resource": resource,
                "result": result,
                "metadata": metadata or {},
            },
        )

    def get_stats(self) -> dict[str, Any]:
        base = super().get_stats()
        return {
            **base,
            "threats_detected": self._threat_count,
            "audit_logs": self._audit_count,
        }


def get_safety_domain() -> SafetyNeuroDomain:
    return SafetyNeuroDomain.registered()
