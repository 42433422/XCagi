"""Persist an owner enrollment and its independent notification grants in one host transaction."""

from __future__ import annotations

import copy
import json
import uuid
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.employee.registration_window import enrollment_matches, window_fields

if TYPE_CHECKING:
    from app.application.employee_runtime.scheduler import EmployeeCronJob


_ENROLLMENT_FIELDS = (
    "user_id", "tenant_id", "actor_id", "mod_id", "active_mod_id", "employee_id",
    "employee_tool_allowlist", "mutation_policy", "workspace_root", "workspace_id", "workspace_path",
    "service_source", "template_base_dir", "route_module", "_actor_authorization", "_mod_authorization",
)


def set_registration(
    job: EmployeeCronJob,
    context: dict[str, Any],
    *,
    enabled: bool,
    repository: SQLAlchemyAgentRunRepository,
    window: dict | None = None,
    notify_on_execution_failure: bool | None = None,
    notify_on_result_ready: bool | None = None,
) -> None:
    """Persist opt-in/out in the existing reserved host preference table; no task is executed."""
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.employee_runtime import scheduler_canonical as cron
    from app.db.models import UserPreference
    from app.domain.employee.cron_failure_notice import registration_notice_grant
    from app.domain.shared_services.user_preference_service import _lock_preference_write

    cron._assert_context(context)
    from app.application.admin_control.duty_dispatch import (
        management_dispatch_target,
        platform_employee_actor,
    )

    if (
        management_dispatch_target(job.employee_id)
        and job.employee_id != "user-customer-service-officer"
        and not platform_employee_actor(context)
    ):
        raise cron.UnifiedTaskConflictError("管理定时作业需要当前平台管理员授权")
    if enabled:
        if not job.enabled or "_credential_authorization" in context:
            raise cron.UnifiedTaskConflictError("定时登记需要已启用任务及非委托授权")
        request = {"employee_id": job.employee_id, "task": job.task, "input": {}}
        if actor_tool_denial("employee", "execute", context, request) is not None:
            raise cron.UnifiedTaskConflictError("当前账号未获定时员工执行权限")
    safe = {key: copy.deepcopy(context[key]) for key in _ENROLLMENT_FIELDS if key in context}
    scope_hash = authorization_scope_hash(context)
    if enabled and authorization_scope_hash(safe) != scope_hash:
        raise cron.UnifiedTaskConflictError("当前授权包含不可持续的单次任务凭据")
    owner = cron._REGISTRATION_PREFIX + cron.task_id(job, context)
    with repository.transaction() as db:
        _lock_preference_write(db, owner, cron._REGISTRATION_KEY)
        row = cron._registration_record(db, job, context, lock=True)
        old = cron._registration_payload(row)
        bounds = (
            window_fields(old, window)
            if enabled
            else {k: old.get(k) for k in ("effective_start", "effective_end")}
        )
        # Renewing the same enrollment must not erase an already due occurrence.
        unchanged = (
            enabled
            and old.get("scope_hash") == scope_hash
            and all(old.get(key) == value for key, value in bounds.items())
            and enrollment_matches(old, job)
            and isinstance(old.get("registered_at"), str)
        )
        generation = cron._registration_generation(old) if unchanged else uuid.uuid4().hex
        grants = {}
        for key, selection, label in (
            ("failure_notice_grant", notify_on_execution_failure, "失败"),
            ("result_notice_grant", notify_on_result_ready, "结果"),
        ):
            if selection is not None and type(selection) is not bool:
                raise cron.UnifiedTaskConflictError(f"{label}提醒需要登记负责人明确选择")
            grant = registration_notice_grant(
                enabled=enabled, same_enrollment=unchanged, previous=old.get(key), requested=selection
            )
            if grant:
                grants[key] = grant
        if row is None:
            row = UserPreference(user_id=owner, preference_key=cron._REGISTRATION_KEY)
            db.add(row)
        row.preference_value = json.dumps(
            {
                "enabled": enabled,
                "job_id": job.job_id,
                "employee_id": job.employee_id,
                "registered_at": old["registered_at"] if unchanged else cron.datetime.now(cron.UTC).isoformat(),
                "scope_hash": scope_hash,
                "generation": generation,
                **job.calendar_fields(),
                "context": safe if enabled else {},
                **bounds,
                **grants,
            },
            allow_nan=False,
        )
