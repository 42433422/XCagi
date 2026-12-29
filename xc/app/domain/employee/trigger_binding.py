"""员工触发绑定值对象。

把 manifest 顶层 ``triggers``（on_error / on_quality_fail / on_coverage_miss）
+ ``sla``（escalate_to_human / timeout）建模为「该员工应订阅的事件类型 + 预算约束」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from xcagi_core import event_model_budget_remaining, trigger_limits

from app.domain.employee.events import event_types_for_triggers


@dataclass(frozen=True)
class TriggerBinding:
    employee_id: str
    event_types: tuple[str, ...] = ()
    max_patch_budget_tokens: int = 0
    max_patch_steps: int = 0
    escalate_to_human: bool = False
    required_autonomy_level: int | None = None

    @property
    def active(self) -> bool:
        return bool(self.event_types)

    def repair_limits(self) -> dict[str, Any]:
        return {
            "max_patch_budget_tokens": self.max_patch_budget_tokens,
            "max_patch_steps": self.max_patch_steps,
            "escalate_to_human": self.escalate_to_human,
        }

    @classmethod
    def from_manifest(cls, employee_id: str, manifest: dict[str, Any] | None) -> TriggerBinding:
        def section(config, key):
            value = config.get(key) if isinstance(config, dict) else None
            return value if isinstance(value, dict) else {}

        employee = str(employee_id or "").strip()
        v2 = section(manifest, "employee_config_v2")
        triggers = section(manifest, "triggers") or section(v2, "triggers")
        sla = section(manifest, "sla") or section(v2, "sla")
        level = triggers.get("required_autonomy_level")
        if "required_autonomy_level" in triggers and (
            type(level) is not int or not 4 <= level <= 6
        ):
            return cls(employee)
        try:
            limits = trigger_limits(triggers, sla)
        except ValueError:
            # An invalid policy cannot silently downgrade to an ordinary trigger.
            return cls(employee)
        return cls(employee, tuple(event_types_for_triggers(triggers)), *limits, level)


EVENT_BINDING_KEY = "_employee_event_binding"


def event_repair_limits(context: dict[str, Any]) -> tuple[int, int, bool]:
    """Read only the host-frozen subscription policy, never event request parameters."""
    marker = context.get(EVENT_BINDING_KEY)
    return (0, 0, False) if marker is None else trigger_limits(marker, marker)


__all__ = [
    "EVENT_BINDING_KEY",
    "TriggerBinding",
    "event_model_budget_remaining",
    "event_repair_limits",
]
