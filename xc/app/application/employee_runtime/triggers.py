"""Deliver employee event subscriptions through their original host receipt and Agent task."""

from __future__ import annotations

import json
import logging
from functools import partial
from typing import Any
from uuid import uuid4

from xcagi_core import employee_event_recipient

from app.application.employee_runtime.loader import (
    list_installed_pack_records,
    verify_direct_python_pack_trust,
)
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.session import get_host_db
from app.domain.employee.events import (
    EVENT_CAMPUS_REPORT_READY,
    EVENT_COVERAGE_MISSED,
    EVENT_QUALITY_FAILED,
    EVENT_TASK_FAILED,
)
from app.domain.employee.trigger_binding import (
    EVENT_BINDING_KEY,
    TriggerBinding,
    event_repair_limits,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
from app.mod_sdk import product_plane
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS
from app.utils.time import utc_now_naive

logger = logging.getLogger(__name__)

# employee_id -> list[(event_type, subscription)]

_ACTIVE_SUBSCRIPTIONS: dict[str, list[tuple[str, Any]]] = {}


def _event_recipient_matches(event_type: str, data: dict[str, Any], employee_id: str) -> bool:
    if event_type == EVENT_CAMPUS_REPORT_READY:
        return data.get("employee_id") == employee_id == "intake-dispatcher"
    return employee_event_recipient(event_type == EVENT_TASK_FAILED, data, employee_id)


def _event_matches_employee(event: Any, employee_id: str) -> bool:
    payload = getattr(event, "payload", None) or {}
    if not isinstance(payload, dict):
        return True
    return _event_recipient_matches(getattr(event, "event_type", ""), payload, employee_id)


_SOURCE = "employee_trigger"
_CAMPUS_REPORT_TASK = "校园员工报告待小X汇总：只按原报告编号读取受信回执，不直接微信外发。"
EVENT_RECEIPT = "_employee_event_receipt"


def _installed_employees():
    for record in list_installed_pack_records():
        manifest = record.get("manifest") or {}
        employee = str(record.get("pack_id") or manifest.get("id") or "").strip()
        if employee:
            yield employee, manifest, record.get("pack_dir")


def _eligible_binding(employee: str, manifest: dict[str, Any], pack_dir: Any) -> TriggerBinding | None:
    binding = TriggerBinding.from_manifest(employee, manifest)
    if not binding.active or not product_plane.employee_pack_allowed_in_runtime(employee, manifest):
        return None
    if not product_plane.automatic_employee_runtime_enabled():
        # Never enable control-plane employees or schedules in the enterprise plane.
        if binding.required_autonomy_level is None or not pack_dir:
            return None
        if not verify_direct_python_pack_trust(pack_dir)[0]:
            return None
    return binding


def _trigger_recipient_bindings(
    event_type: str, data: dict[str, Any], context=None
) -> dict[str, tuple[str, TriggerBinding]]:
    if event_type == EVENT_CAMPUS_REPORT_READY:
        from app.application.employee_runtime.loader import company_duty_pack

        employee = "intake-dispatcher"
        if data.get("employee_id") != employee or not context:
            return {}
        pack = company_duty_pack(employee, context)
        if not pack or not verify_direct_python_pack_trust(pack["pack_dir"], context=context)[0]:
            return {}
        manifest = pack["manifest"]
        binding = TriggerBinding.from_manifest(employee, manifest)
        return {employee: (canonical_hash(manifest), binding)} if event_type in binding.event_types else {}
    recipients = {}
    for employee, manifest, pack_dir in _installed_employees():
        if not _event_recipient_matches(event_type, data, employee):
            continue
        binding = _eligible_binding(employee, manifest, pack_dir)
        if binding is not None and event_type in binding.event_types:
            recipients[employee] = (canonical_hash(manifest), binding)
    return recipients


def _event_life_id(context: dict[str, Any]) -> str | None:
    from app.application.tenant_workspace_prefs import workspace_life_identity

    try:
        identity = workspace_life_identity(int(context["user_id"]))
        if identity and str(identity["tenant_id"]) == str(context["tenant_id"]):
            return identity["life_id"]
    except RECOVERABLE_ERRORS as exc:
        logger.info("employee event identity unavailable (%s)", type(exc).__name__)
    return None


def _autonomy_event_allowed(
    context: dict[str, Any], level: int | None, original_life_id: str | None
) -> bool:
    if level is None:
        return True  # Existing management-plane triggers keep their original contract.
    from app.application.tenant_workspace_prefs import enforce_autonomy_for_actor

    if not original_life_id:
        return False
    try:
        actor_id = int(context["user_id"])
        enforce_autonomy_for_actor(
            actor_id, required_level=level, expected_scope=(str(context["tenant_id"]), original_life_id)
        )
    except RECOVERABLE_ERRORS as exc:
        logger.info("employee autonomy admission denied (%s)", type(exc).__name__)
        return False
    return True


def queued_employee_event_allowed(
    context: dict[str, Any], params: dict[str, Any] | None
) -> bool:
    """Recheck the original subscriber, manifest, budget and live autonomy."""
    policy = context.get(EVENT_BINDING_KEY)
    if not isinstance(policy, dict) or not isinstance(params, dict):
        return False
    employee = params.get("employee_id")
    event_type = policy.get("event_type")
    if (
        not isinstance(employee, str)
        or employee != policy.get("employee_id")
        or not isinstance(event_type, str)
    ):
        return False
    try:
        current = _trigger_recipient_bindings(event_type, {"employee_id": employee}, context).get(employee)
        if current is None or current[0] != policy.get("manifest_sha256"):
            return False
        binding = current[1]
        level = binding.required_autonomy_level
        if policy.get("required_autonomy_level", level) != level:
            return False
        if event_repair_limits(context) != (
            binding.max_patch_budget_tokens,
            binding.max_patch_steps,
            binding.escalate_to_human,
        ):
            return False
        return _autonomy_event_allowed(context, level, policy.get("life_id"))
    except RECOVERABLE_ERRORS:
        return False


def queued_campus_report_allowed(context: dict[str, Any], params: dict[str, Any]) -> bool:
    """Additional original receipt check for this one tenant-owned management event."""
    from app.application.wechat_reception import _campus_module
    from app.infrastructure.auth.agent_mod_scope import primary_admin

    policy = context.get(EVENT_BINDING_KEY) or {}
    inputs = params.get("input") or {}
    employee = params.get("employee_id")
    if not isinstance(inputs, dict) or not isinstance(policy, dict):
        return False
    report = inputs.get("report_id")
    locator = policy.get("campus_report_receipt")
    expected_id = "employee_event_" + canonical_hash(["campus_report", str(context.get("user_id")), str(context.get("tenant_id")), report, employee])
    if (set(params) != {"employee_id", "task", "input"} or params.get("task") != _CAMPUS_REPORT_TASK
            or any(context.get(key) != expected_id for key in ("task_id", "turn_id", "idempotency_key"))
            or context.get("source") != _SOURCE or policy.get("event_type") != EVENT_CAMPUS_REPORT_READY
            or not isinstance(locator, str) or len(locator) != 32 or not isinstance(report, str)
            or set(inputs) != {"employee_id", "origin_employee_id", "report_id", "trigger_event"}
            or inputs.get("employee_id") != employee or inputs.get("origin_employee_id") != "campus-sales-employee"
            or inputs.get("trigger_event") != EVENT_CAMPUS_REPORT_READY or not primary_admin(context)
            or not queued_employee_event_allowed(context, params)):
        return False
    payload = {key: inputs[key] for key in ("employee_id", "origin_employee_id", "report_id")}
    with get_host_db() as db:
        row = db.query(NeuroEventLog).filter_by(
            correlation_id=locator, event_type=EVENT_CAMPUS_REPORT_READY, source=_SOURCE,
            domain="employee", side_effect="authorized",
        ).one_or_none()
        if row is None:
            return False
        source = json.loads(row.payload)
        if (source.get("event_digest") != canonical_hash([EVENT_CAMPUS_REPORT_READY, payload])
                or (source.get("recipients") or {}).get(employee) != policy.get("manifest_sha256")):
            return False
        original = _original_trigger_context(source, db)
        if original is None:
            return False
        # create_unified_task assigns the task ID only for a missing workspace.
        if not str(original.get("workspace_id") or "").strip():
            original["workspace_id"] = expected_id
        # life_id is intentionally moved to the signed current event policy.
        if any(value != (policy.get("life_id") if key == "life_id" else context.get(key))
               for key, value in original.items()):
            return False
        security_keys = ("_actor_authorization", "_mod_authorization", "_credential_authorization",
                         "user_id", "actor_id", "tenant_id", "mod_id", "active_mod_id",
                         "employee_id", "employee_tool_allowlist", "mutation_policy", "workspace_id",
                         "workspace_path", "service_source", "template_base_dir", "route_module", "trigger_origin")
        if any(original.get(key) != context.get(key) for key in security_keys):
            return False
    check = getattr(_campus_module(), "has_pending_xiaox_report", None)
    return bool(callable(check) and check(int(context["user_id"]), str(context["tenant_id"]), report))


def recheck_employee_event_admission(run: Any) -> bool:
    """Revalidate persisted event tasks, including their native descendants."""
    context = run.metadata.get("runtime_context") or {}
    policy = context.get(EVENT_BINDING_KEY)
    task_id = str(context.get("task_id") or "")
    if policy is None:
        return not task_id.startswith("employee_event_") and context.get("source") != _SOURCE
    if not isinstance(policy, dict):
        return False
    from app.infrastructure.auth.agent_mod_scope import validate_actor_context

    if str(context.get("user_id")) != str(run.user_id) or validate_actor_context(context):
        return False
    return queued_employee_event_allowed(context, {"employee_id": policy.get("employee_id")})


def bind_employee_event(
    event_type: str, payload: dict[str, Any], runtime_context: dict[str, Any]
) -> dict[str, Any]:
    """Bind a host-authorized event to its original subscribers without recording a credential."""
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        validate_actor_context,
    )

    data = {k: v for k, v in payload.items() if k != EVENT_RECEIPT}
    from app.application.admin_control.duty_dispatch import (
        management_dispatch_target,
        platform_employee_actor,
    )

    platform = platform_employee_actor(runtime_context) if not runtime_context.get("tenant_id") else False
    if (not runtime_context.get("tenant_id") and not platform) or validate_actor_context(runtime_context):
        raise AgentModAuthorizationError("员工事件需要有效的原租户与登录授权")
    bindings = _trigger_recipient_bindings(event_type, data, runtime_context)
    if platform:
        bindings = {owner: binding for owner, binding in bindings.items() if management_dispatch_target(owner)}
    if not bindings:
        return data
    # The existing event log holds references and the digest of the original sealed
    # authority. Session credentials and approval tokens must never travel on the bus or log.
    scope = {
        key: runtime_context[key]
        for key in (
            "user_id", "actor_id", "tenant_id", "mod_id", "active_mod_id", "employee_id",
            "employee_tool_allowlist", "mutation_policy", "workspace_id", "workspace_path",
            "service_source", "template_base_dir", "route_module",
        )
        if key in runtime_context
    }
    scope.setdefault("tenant_id", "")
    if any(binding.required_autonomy_level is not None for _, binding in bindings.values()):
        # Freeze the publisher's host-resolved identity before the bus can delay delivery.
        scope["life_id"] = _event_life_id(runtime_context)
    if origin := runtime_context.get("run_id"):
        scope["trigger_origin"] = {
            "run_id": str(origin),
            "task_id": str(runtime_context.get("task_id") or ""),
        }
    delegated = "_credential_authorization" in runtime_context
    if delegated and not origin:
        raise AgentModAuthorizationError("委托凭据需要可验证的原任务回执")
    sealed = {
        k: runtime_context[k]
        for k in ("_actor_authorization", "_mod_authorization", "_credential_authorization")
        if k in runtime_context
    }
    receipt = {
        "scope": scope,
        "session_row_id": sealed["_actor_authorization"]["session_row_id"],
        "authority_digest": canonical_hash({**scope, **sealed}),
        "delegated": delegated,
        "recipients": {employee: digest for employee, (digest, _) in bindings.items()},
        "event_digest": canonical_hash([event_type, data]),
    }
    locator = uuid4().hex
    with get_host_db() as db:
        db.add(
            NeuroEventLog(
                created_at=utc_now_naive(),
                event_type=event_type,
                source=_SOURCE,
                domain="employee",
                side_effect="authorized",
                correlation_id=locator,
                payload=json.dumps(receipt, allow_nan=False),
            )
        )
    return {**data, EVENT_RECEIPT: locator}


def _original_trigger_context(source: dict[str, Any], db) -> dict[str, Any] | None:
    """Rebuild current authority from the host session, and match its original sealed digest."""
    from app.db.models.user import Session
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        bind_agent_actor_scope,
        bind_agent_mod_scope,
    )

    context = dict(source["scope"])
    session = db.get(Session, source["session_row_id"])
    if session is None:
        return None
    identity = {
        "session_id": session.session_id,
        "user_id": str(context["user_id"]),
        "mod_id": str(context.get("mod_id") or context.get("active_mod_id") or ""),
    }
    try:
        context["_actor_authorization"] = bind_agent_actor_scope(
            **identity, execution_tenant_id=str(context["tenant_id"])
        )
        if identity["mod_id"]:
            context["_mod_authorization"] = bind_agent_mod_scope(**identity)
    except AgentModAuthorizationError:
        return None
    if source["delegated"]:
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.application.agent_orchestrator.task_models import tenant_id_of_run

        parent = get_agent_run_repository().get(context["trigger_origin"]["run_id"])
        if (
            parent is None
            or parent.user_id != identity["user_id"]
            or tenant_id_of_run(parent) != str(context["tenant_id"])
        ):
            return None
        context["_credential_authorization"] = (parent.metadata.get("runtime_context") or {}).get(
            "_credential_authorization"
        )
    return context if canonical_hash(context) == source["authority_digest"] else None


def _make_handler(employee_id: str, binding: TriggerBinding):
    def handle(event: Any):
        from app.application.agent_orchestrator import AgentOrchestrator
        from app.application.agent_orchestrator.runtime_context import without_runtime_identity
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial
        from app.application.agent_orchestrator.unified_task import create_unified_task
        from app.application.employee_runtime.metrics import record_employee_trigger
        from app.infrastructure.auth.agent_mod_scope import validate_actor_context
        from app.infrastructure.tenant_scope import tenant_scope
        from app.infrastructure.workspace import workspace_root
        event_type = getattr(event, "event_type", "")
        if (
            event_type not in binding.event_types
            or not _event_matches_employee(event, employee_id)
            or not isinstance(event.payload, dict)
        ):
            return
        payload = dict(event.payload)
        locator = payload.pop(EVENT_RECEIPT, None)
        if not isinstance(locator, str) or len(locator) != 32:
            return
        with get_host_db() as db:
            row = (
                db.query(NeuroEventLog)
                .filter_by(
                    correlation_id=locator,
                    event_type=event_type,
                    source=_SOURCE,
                    domain="employee",
                    side_effect="authorized",
                )
                .one_or_none()
            )
            if row is None:
                return
            source = json.loads(row.payload)
            context = _original_trigger_context(source, db)
            current = _trigger_recipient_bindings(event_type, payload, context).get(employee_id)
            if (
                source["event_digest"] != canonical_hash([event_type, payload])
                or employee_id not in source["recipients"]
                or current is None
                or current[0] != source["recipients"][employee_id]
            ):
                return
        if context is None or validate_actor_context(context):
            return
        # Re-read the installed policy, not the stale subscription or payload.
        original_life_id = context.pop("life_id", None)
        if not _autonomy_event_allowed(context, current[1].required_autonomy_level, original_life_id):
            return
        if event_type == EVENT_CAMPUS_REPORT_READY:
            from app.application.wechat_reception import _campus_module
            from app.infrastructure.auth.agent_mod_scope import primary_admin
            import re

            if (set(payload) != {"employee_id", "origin_employee_id", "report_id"}
                    or payload.get("origin_employee_id") != "campus-sales-employee"
                    or not isinstance(payload.get("report_id"), str)
                    or not re.fullmatch(r"[0-9a-f]{16}", payload["report_id"])
                    or not primary_admin(context)):
                return
            check = getattr(_campus_module(), "has_pending_xiaox_report", None)
            if not callable(check) or not check(int(context["user_id"]), str(context["tenant_id"]), payload["report_id"]):
                return
            task = _CAMPUS_REPORT_TASK
        else:
            task = str(
                payload.get("task") or payload.get("message") or f"事件触发 remediation：{event_type}"
            )
        inputs = {
            key: value for key, value in without_runtime_identity(payload).items()
            if key not in {
                "runtime_context", "_runtime_context", "agent_run_id", "run_id", "task_id",
                "call_id", "turn_id", "session_id", "idempotency_key", "approved_write",
                "allow_write", "write_token", "approval_token", "action_id", "chat_approval_mode",
            }
        }
        inputs.update(employee_id=employee_id, trigger_event=event_type)
        params = {"employee_id": employee_id, "task": task, "input": inputs}
        identifier = "employee_event_" + canonical_hash(
            ["campus_report", str(context["user_id"]), str(context["tenant_id"]), payload.get("report_id"), employee_id]
            if event_type == EVENT_CAMPUS_REPORT_READY else [locator, employee_id]
        )
        context[EVENT_BINDING_KEY] = {
            "employee_id": employee_id,
            "event_type": event_type,
            "manifest_sha256": current[0],
            "required_autonomy_level": current[1].required_autonomy_level,
            **current[1].repair_limits(),
        }
        if event_type == EVENT_CAMPUS_REPORT_READY:
            context[EVENT_BINDING_KEY]["campus_report_receipt"] = locator
        if current[1].required_autonomy_level is not None:
            context[EVENT_BINDING_KEY]["life_id"] = original_life_id
        context.update(
            source=_SOURCE,
            task_type="employee",
            turn_id=identifier,
            idempotency_key=identifier,
            workspace_root=str(workspace_root()),
        )
        with tenant_scope(int(context["tenant_id"]) if context.get("tenant_id") else None):
            if actor_tool_denial("employee", "execute", context, params):
                return
            admission = create_unified_task(
                orchestrator=AgentOrchestrator(),
                user_id=str(context["user_id"]),
                task_id=identifier,
                title=task,
                message=task,
                tool_id="employee",
                action="execute",
                params=params,
                runtime_context=context,
                dispatch_ready=True,
                bind_task_conversation=event_type != EVENT_CAMPUS_REPORT_READY,
            )
        if not admission.deduplicated:
            record_employee_trigger(employee_id, event_type)
        return admission

    return handle


def _unsubscribe_employee(bus: Any, employee_id: str) -> None:
    for _event_type, sub in _ACTIVE_SUBSCRIPTIONS.pop(employee_id, []):
        try:
            bus.unsubscribe(sub)
        except RECOVERABLE_ERRORS:
            logger.debug("unsubscribe employee trigger failed", exc_info=True)


def refresh_employee_triggers(pack_id: str | None = None) -> dict[str, Any]:
    """扫描已安装员工包并（重新）注册 NeuroBus 触发订阅。"""
    enterprise_plane = not product_plane.automatic_employee_runtime_enabled()
    try:
        from app.neuro_bus.bus import get_neuro_bus

        bus = get_neuro_bus()
    except RECOVERABLE_ERRORS:
        logger.debug("refresh_employee_triggers: NeuroBus unavailable", exc_info=True)
        return {"registered": [], "error": "NeuroBus unavailable"}

    pid_filter = str(pack_id or "").strip()
    registered: list[dict[str, Any]] = []
    active: set[str] = set()

    for eid, manifest, pack_dir in _installed_employees():
        if pid_filter and eid != pid_filter:
            continue

        _unsubscribe_employee(bus, eid)
        binding = _eligible_binding(eid, manifest, pack_dir)
        if binding is None:
            continue

        subs: list[tuple[str, Any]] = []
        handler = _make_handler(eid, binding)
        employee_filter = partial(_event_matches_employee, employee_id=eid)
        for event_type in binding.event_types:
            sub = bus.subscribe(
                event_type, handler, priority=5, is_async=False, filter_fn=employee_filter
            )
            subs.append((event_type, sub))
            registered.append({"employee_id": eid, "event_type": event_type})

        _ACTIVE_SUBSCRIPTIONS[eid] = subs
        active.add(eid)
        logger.info("employee triggers registered (event_count=%d)", len(subs))

    for eid in list(_ACTIVE_SUBSCRIPTIONS):
        if (not pid_filter or eid == pid_filter) and eid not in active:
            _unsubscribe_employee(bus, eid)
    result = {
        "registered": registered,
        "active_employees": list(_ACTIVE_SUBSCRIPTIONS.keys()),
        "event_types": sorted({e for subs in _ACTIVE_SUBSCRIPTIONS.values() for e, _ in subs}),
    }
    if enterprise_plane:
        result["disabled_by_product_plane"] = not bool(_ACTIVE_SUBSCRIPTIONS)
    return result


def publish_campus_report_ready(report_id: str, receiver_employee_id: str, runtime_context: dict[str, Any]) -> dict[str, Any]:
    """Publish only a scoped report reference to an already-authorized signed subscriber.
    The receiver must come from host-managed subscription configuration, never from a chat label.
    """
    from app.application.admin_control.duty_dispatch import management_dispatch_target
    from app.application.wechat_reception import _campus_module
    from app.infrastructure.auth.agent_mod_scope import primary_admin, validate_actor_context
    import re

    if not re.fullmatch(r"[0-9a-f]{16}", report_id or "") or not runtime_context.get("tenant_id"):
        return {"ok": False, "status": "unbound_report"}
    if validate_actor_context(runtime_context) or not primary_admin(runtime_context):
        return {"ok": False, "status": "owner_authorization_missing"}
    if not management_dispatch_target(receiver_employee_id):
        return {"ok": False, "status": "receiver_not_authorized"}
    module = _campus_module()
    check = getattr(module, "has_pending_xiaox_report", None)
    if not callable(check) or not check(int(runtime_context["user_id"]), str(runtime_context["tenant_id"]), report_id):
        return {"ok": False, "status": "unbound_report"}
    payload = {"employee_id": receiver_employee_id, "origin_employee_id": "campus-sales-employee",
               "report_id": report_id}
    recipients = _trigger_recipient_bindings(EVENT_CAMPUS_REPORT_READY, payload, runtime_context)
    if receiver_employee_id not in recipients:
        return {"ok": False, "status": "signed_subscription_missing"}
    bound = bind_employee_event(EVENT_CAMPUS_REPORT_READY, payload, runtime_context)
    if not bound.get(EVENT_RECEIPT):
        return {"ok": False, "status": "event_authority_missing"}
    from app.neuro_bus.events.events_base import NeuroEvent

    # Tool workers have no long-lived bus. Deliver the sealed event to its
    # scoped subscriber before the process exits, using the same SQL admission.
    handler = _make_handler(receiver_employee_id, recipients[receiver_employee_id][1])
    admission = handler(NeuroEvent(EVENT_CAMPUS_REPORT_READY, bound))
    if admission is None:
        return {"ok": False, "status": "event_not_accepted"}
    return {"ok": True, "status": "task_created", "run_id": admission.run.run_id,
            "deduplicated": admission.deduplicated}


def publish_employee_task_failed(
    employee_id: str,
    *,
    task: str = "",
    message: str = "",
    extra: dict[str, Any] | None = None,
    runtime_context: dict[str, Any] | None = None,
) -> bool:
    """辅助：发布员工任务失败事件（供 executor / 外部调用）。"""
    try:
        from app.neuro_bus.bus import get_neuro_bus
        from app.neuro_bus.events.events_base import NeuroEvent

        payload = dict(extra or {})
        payload.update(origin_employee_id=employee_id, employee_id=employee_id, task=task, message=message)
        payload.pop(EVENT_RECEIPT, None)
        if runtime_context:
            payload = bind_employee_event(EVENT_TASK_FAILED, payload, runtime_context)
        event = NeuroEvent(EVENT_TASK_FAILED, payload)
        try:
            published = get_neuro_bus().publish(event)
        except BOUNDARY_ERRORS:
            logger.debug("publish_employee_task_failed skipped", exc_info=True)
            return False
        return bool(published)
    except RECOVERABLE_ERRORS:
        logger.debug("publish_employee_task_failed skipped", exc_info=True)
        return False


__all__ = [
    "EVENT_COVERAGE_MISSED",
    "EVENT_QUALITY_FAILED",
    "EVENT_TASK_FAILED",
    "publish_employee_task_failed",
    "refresh_employee_triggers",
]
