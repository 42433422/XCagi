"""Single source of truth for every autonomous action risk decision.

Callers may adapt their legacy payloads, but risk classification, medium-policy
handling, approval validation, hard boundaries and audit writes live here.
"""

from __future__ import annotations

import copy
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from app.domain.autonomy.approval_policy import approval_evidence, human_approval_evidence
from app.domain.autonomy.risk_policy import RiskPolicyCatalog
from app.domain.autonomy.risk_types import (
    HighRiskPolicy,
    MediumRiskPolicy,
    ProhibitedActionError,
    RiskDecision,
    RiskLevel,
    aggregate_risk_decisions,
    enum_value,
    parse_risk_level,
)

UTC = timezone.utc  # noqa: UP017 - MODstore imports this module on Python 3.10


class AutonomyGuard:
    _preview_only = False

    def __init__(
        self,
        *,
        registry_path: str | Path | None = None,
        boundaries_path: str | Path | None = None,
        audit_sink: Any | None = None,
    ) -> None:
        self._policy = RiskPolicyCatalog(
            registry_path=registry_path,
            boundaries_path=boundaries_path,
        )
        self.registry_path = self._policy.registry_path
        self.boundaries_path = self._policy.boundaries_path
        # Retain private aliases for compatibility with diagnostic callers.
        self._registry = self._policy.registry
        self._boundaries = self._policy.boundaries
        self._veto_boundaries = self._policy.veto_boundaries
        self.medium_risk_policy = self._policy.medium_risk_policy
        self.high_risk_policy: HighRiskPolicy = self._policy.high_risk_policy
        self._audit_sink = audit_sink
        self._record_config_state()

    def _audit(self, record: dict[str, Any]) -> dict[str, Any]:
        if self._preview_only:
            return record
        if self._audit_sink is not None:
            result = self._audit_sink(record)
            return result if isinstance(result, dict) else record
        from app.domain.autonomy.audit_log import append_autonomy_audit

        return append_autonomy_audit(record)

    def _record_config_state(self) -> None:
        current = self.medium_risk_policy.value
        previous = None
        if self._audit_sink is None:
            from app.domain.autonomy.audit_log import latest_action_event

            previous = latest_action_event("__configuration__")
        previous_policy = str((previous or {}).get("policy") or "")
        if previous_policy == current:
            return
        self._audit(
            {
                "action_id": f"config:{uuid.uuid4().hex}",
                "action": "__configuration__",
                "risk_level": RiskLevel.LOW.name,
                "decision": "config_changed" if previous else "config_loaded",
                "outcome": "medium_risk_policy_active",
                "event_type": "config",
                "policy": current,
                "source": "autonomy_guard.startup",
                "metadata": {
                    "previous_medium_risk_policy": previous_policy or None,
                    "registry_path": str(self.registry_path),
                    "boundaries_path": str(self.boundaries_path),
                },
            }
        )

    def registry_snapshot(self) -> dict[str, Any]:
        return self._policy.registry_snapshot()

    def workflow_tools_json(self, tool_id: str | None = None) -> str:
        """Snapshot only the requested policy subtree, preserving JSON value types."""
        tools = self._policy.registry.get("tools") or {}
        if tool_id is not None:
            tools = {tool_id: tools[tool_id]} if tool_id in tools else {}
        return json.dumps(tools, ensure_ascii=False)

    def boundaries_snapshot(self) -> dict[str, str]:
        return self._policy.boundaries_snapshot()

    def veto_boundaries_snapshot(self) -> dict[str, str]:
        return self._policy.veto_boundaries_snapshot()

    def autonomous_action_names(self) -> frozenset[str]:
        return self._policy.autonomous_action_names()

    def list_code_write_tools(self) -> frozenset[str]:
        return self._policy.list_code_write_tools()

    def register_actions(
        self,
        tool_id: str,
        *,
        description: str = "",
        actions: dict[str, Any] | None = None,
    ) -> None:
        self._policy.register_actions(tool_id, description=description, actions=actions)

    def replace_mcp_tools(self, snapshot: dict[str, Any]) -> None:
        self._policy.replace_mcp_tools(snapshot)

    def get_action_spec(self, tool_id: str, operation: str) -> dict[str, Any] | None:
        return self._policy.get_action_spec(tool_id, operation)

    def requires_write_approval(self, tool_id: str, operation: str = "execute") -> bool:
        return self._policy.requires_write_approval(tool_id, operation)

    def requires_write_approval_for_spec(self, spec: dict[str, Any]) -> bool:
        return self._policy.requires_write_approval_for_spec(spec)

    def list_write_tools(self) -> frozenset[str]:
        return self._policy.list_write_tools()

    def aggregate_decisions(
        self,
        node_decisions: Iterable[tuple[str, RiskDecision]],
        *,
        action: str,
        action_id: str,
    ) -> RiskDecision:
        return aggregate_risk_decisions(
            node_decisions,
            action=action,
            action_id=action_id,
        )

    def assess_employee_risk(
        self,
        manifest: dict[str, Any],
        handlers: Iterable[str],
        payload: dict[str, Any] | None = None,
    ) -> tuple[RiskLevel, str]:
        return self._policy.assess_employee_risk(manifest, handlers, payload)

    def preview(
        self, action: Any, context: dict[str, Any], *, action_id: str, source: str,
        session_scope: str | None = None,
    ) -> RiskDecision:
        """Read the current policy and cooldown without recording a grant before execution."""
        preview = copy.copy(self)
        preview._preview_only = True
        return preview.evaluate(action, context, action_id=action_id, source=source, session_scope=session_scope)

    def evaluate(
        self,
        action: Any,
        context: dict[str, Any] | None = None,
        *,
        action_id: str | None = None,
        source: str = "runtime",
        session_scope: str | None = None,
    ) -> RiskDecision:
        ctx = dict(context or {})
        action_name, explicit_level, tool_id, operation, metadata = self._normalize_action(action)
        action_name = self._policy.canonical_action(action_name)
        resolved_action_id = str(
            action_id
            or metadata.get("action_id")
            or metadata.get("idempotency_key")
            or uuid.uuid4().hex
        )

        prohibited_reason = self._boundaries.get(action_name)
        if prohibited_reason:
            self._audit_decision(
                action=action_name,
                action_id=resolved_action_id,
                risk=RiskLevel.BLOCKED,
                decision="prohibited",
                outcome="exception_raised",
                reason=prohibited_reason,
                rollback_path=self._rollback_path(action_name),
                source=source,
                context=ctx,
            )
            raise ProhibitedActionError(
                action_name, prohibited_reason, action_id=resolved_action_id
            )

        autonomous = self._policy.autonomous_action_spec(action_name)
        spec = autonomous if autonomous is not None else self._policy.resolve_tool_spec(
            action_name, tool_id, operation
        )
        approver = ""
        if spec is None and explicit_level is None:
            risk, decision = RiskLevel.BLOCKED, "blocked"
            reason, rollback_path = "unregistered autonomous action; fail-closed", "not_registered"
        else:
            import xcagi_core

            spec = spec or {}
            base = parse_risk_level(spec.get("risk"), default=explicit_level or RiskLevel.BLOCKED)
            rollback_path = str(spec.get("rollback_path") or metadata.get("rollback_path") or "")
            veto = self._veto_boundaries.get(action_name)
            # Explicit caller escalation must not manufacture a registry opt-in.
            release = (
                action_name == "apply_release_to_cvm"
                and autonomous is not None
                and base == RiskLevel.HIGH
                and autonomous.get("allow_auto_execute") is True
            )

            def session_authorized() -> bool:
                # Authority comes from the host, never from model arguments.
                if session_scope == "desktop_session":
                    return (
                        source == "agent_orchestrator.chat_auto_approval"
                        and spec.get("approval") == session_scope
                        and spec.get("allow_auto_execute") is not False
                    )
                return bool(
                    (
                        session_scope != "enterprise_owner"
                        or spec.get("data_scope") in {"owner", "tenant"}
                    )
                    and source == "agent_orchestrator.chat_auto_approval"
                    and spec
                    and spec.get("allow_auto_execute") is not False
                    and not spec.get("approval")
                    and not self._policy.requires_write_approval_for_spec(spec)
                    and not self._policy.requires_write_approval(tool_id, operation)
                    and (autonomous or {}).get("allow_auto_execute") is not False
                )

            level, decision, reason = xcagi_core.autonomy_requirement(
                (base, explicit_level or ""),
                bool(veto),
                bool(spec["allow_auto_execute"]) if "allow_auto_execute" in spec else None,
                (autonomous is not None, release),
                (self.medium_risk_policy, self.high_risk_policy),
                (session_scope if isinstance(session_scope, str) else "", session_authorized),
                lambda: self._cooldown_active(action_name),
            )
            risk = base if level == base else RiskLevel(level)
            if decision == "session":
                decision = "auto_approve"
                reason = f"{session_scope}: {reason}"
            elif decision == "veto":
                approved, approver = human_approval_evidence(ctx)
                decision = "approved" if approved else "require_human"
                reason = (
                    f"requires_veto accepted by human ({approver}): {veto}"
                    if approved
                    else f"requires_veto boundary: {veto}"
                )
            elif decision == "require_human":
                # Legacy medium evidence is never valid for a veto or an automatic action.
                approved, approver = approval_evidence(ctx, risk)
                if approved:
                    decision = "approved"
                    reason = f"risk accepted by human approval ({approver})"
                elif risk == RiskLevel.MEDIUM:
                    reason = f"medium_risk_policy={self.medium_risk_policy.value}"
                else:
                    reason = f"{risk.name} risk requires human approval"

        allowed = decision in {"allow", "auto_approve", "approved"}
        policy = self._audit_decision(
            action=action_name,
            action_id=resolved_action_id,
            risk=risk,
            decision=decision,
            outcome="allowed" if allowed else "not_executed",
            reason=reason,
            rollback_path=rollback_path,
            source=source,
            context=ctx,
            approver=approver,
        )
        return RiskDecision(
            requires_confirmation=decision in {"require_human", "cooldown"},
            reason=reason,
            allowed=allowed,
            risk_level=risk,
            decision=decision,
            action=action_name,
            action_id=resolved_action_id,
            rollback_path=rollback_path,
            policy=policy,
            approver=approver,
        )

    def _normalize_action(
        self, action: Any
    ) -> tuple[str, RiskLevel | None, str, str, dict[str, Any]]:
        metadata: dict[str, Any] = {}
        if isinstance(action, str):
            return action.strip(), None, "", "", metadata
        if isinstance(action, dict):
            metadata = dict(action)
            name = str(action.get("action") or action.get("name") or "").strip()
            tool_id = str(action.get("tool_id") or "").strip()
            operation = str(action.get("operation") or action.get("tool_action") or "").strip()
            if not name and tool_id:
                name = f"{tool_id}.{operation or 'execute'}"
            raw_level = action.get("risk_level", action.get("risk"))
            explicit = parse_risk_level(raw_level) if raw_level is not None else None
            return name or "unknown", explicit, tool_id, operation, metadata
        action_type = getattr(action, "type", None)
        name = enum_value(action_type) or str(getattr(action, "action", "") or "").strip()
        raw_level = getattr(action, "risk", None)
        explicit = parse_risk_level(raw_level) if raw_level is not None else None
        metadata = {
            "idempotency_key": str(getattr(action, "idempotency_key", "") or ""),
            "params": copy.deepcopy(getattr(action, "params", {}) or {}),
        }
        return name or "unknown", explicit, "", "", metadata

    def _rollback_path(self, action: str) -> str:
        return self._policy.rollback_path(action)

    def _cooldown_active(self, action: str) -> bool:
        if self._audit_sink is not None:
            return False
        from app.domain.autonomy.audit_log import latest_action_event

        previous = latest_action_event(action, decisions={"allow", "auto_approve", "approved"})
        if not previous:
            return False
        try:
            ts = datetime.fromisoformat(str(previous.get("timestamp") or ""))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
        except ValueError:
            return False
        return datetime.now(UTC) - ts < timedelta(minutes=60)

    def _policy_label(self, risk: RiskLevel) -> str:
        if risk == RiskLevel.MEDIUM:
            return self.medium_risk_policy.value
        if risk == RiskLevel.HIGH:
            return self.high_risk_policy.value
        return ""

    def _audit_decision(
        self,
        *,
        action: str,
        action_id: str,
        risk: RiskLevel,
        decision: str,
        outcome: str,
        reason: str,
        rollback_path: str,
        source: str,
        context: dict[str, Any],
        approver: str = "",
    ) -> str:
        policy = self._policy_label(risk)
        safe_metadata = {
            "reason": reason,
            "approval_id": str(context.get("approval_id") or "") or None,
            "trigger": str(context.get("trigger") or "") or None,
        }
        self._audit(
            {
                "action_id": action_id,
                "action": action,
                "risk_level": risk.name,
                "decision": decision,
                "approver": approver or None,
                "timestamp": datetime.now(UTC).isoformat(),
                "outcome": outcome,
                "event_type": "decision",
                "policy": policy or None,
                "rollback_path": rollback_path,
                "source": source,
                "metadata": safe_metadata,
            }
        )
        return policy


_GUARD: AutonomyGuard | None = None
_GUARD_POLICY_ENV = ""


def _policy_env_marker() -> str:
    medium = str(os.environ.get("XCAGI_AUTONOMY_MEDIUM_RISK_POLICY") or "").strip().lower()
    high = str(os.environ.get("XCAGI_AUTONOMY_HIGH_RISK_POLICY") or "").strip().lower()
    return f"medium={medium};high={high}"


def get_autonomy_guard() -> AutonomyGuard:
    global _GUARD, _GUARD_POLICY_ENV
    marker = _policy_env_marker()
    if _GUARD is None or marker != _GUARD_POLICY_ENV:
        _GUARD = AutonomyGuard()
        _GUARD_POLICY_ENV = marker
    return _GUARD


def reload_autonomy_guard() -> AutonomyGuard:
    global _GUARD, _GUARD_POLICY_ENV
    _GUARD = AutonomyGuard()
    _GUARD_POLICY_ENV = _policy_env_marker()
    return _GUARD


def evaluate_risk(
    action: Any,
    context: dict[str, Any] | None = None,
    *,
    action_id: str | None = None,
    source: str = "runtime",
) -> RiskDecision:
    return get_autonomy_guard().evaluate(action, context, action_id=action_id, source=source)


__all__ = [
    "AutonomyGuard",
    "MediumRiskPolicy",
    "ProhibitedActionError",
    "RiskDecision",
    "RiskLevel",
    "evaluate_risk",
    "get_autonomy_guard",
    "reload_autonomy_guard",
]
