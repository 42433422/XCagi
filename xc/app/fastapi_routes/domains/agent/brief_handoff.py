"""Receive a market brief through the ordinary scoped management task admission."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.application.admin_control.duty_dispatch import platform_employee_actor
from app.domain.management_brief import original_brief_order
from app.fastapi_routes.domains.agent.route_support import (
    authenticated_runtime_context,
    require_host_for_task_write,
    run_owned_by,
)
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal
from app.utils.path_io.json_records import canonical_digest

router = APIRouter(dependencies=[Depends(require_host_for_task_write)])


async def _authorized(principal):
    context = authenticated_runtime_context({"source": "admin_employee_workspace"}, principal)
    if not principal.is_admin or not await asyncio.to_thread(
        platform_employee_actor, context, interactive=True
    ):
        raise HTTPException(403, "需要当前管理端正式岗位派工权限")


async def preview_authorized(request):
    try:
        principal = require_agent_principal(request, x_user_id=None)
        await _authorized(principal)
        return True
    except HTTPException:
        return False


def _host_key(principal):
    from app.application.desktop_delivery_receipt import desktop_installation_id

    return canonical_digest([desktop_installation_id(), principal.user_id, principal.tenant_id])


async def _market(request, method, path, body=None):
    from app.fastapi_routes.xcmax_admin import _market_admin_proxy

    result = await _market_admin_proxy(request, method, path, json_body=body)
    if isinstance(result, JSONResponse) or not isinstance(result, dict):
        raise HTTPException(409, "无法核对市场原待办，请读取原回执")
    return result


def _original(principal, task_id):
    from app.application.agent_orchestrator import AgentOrchestrator

    service = AgentOrchestrator()
    task = service.get_task(user_id=principal.user_id, tenant_id=principal.tenant_id, task_id=task_id)
    if task is None:
        return None, None
    run = service.get_run(task.root_run_id or task.active_run_id)
    if run is None or not run_owned_by(run, principal):
        raise HTTPException(404, "原宿主任务不存在")
    params = (run.metadata.get("_xiaox_input_data") or {}).get("employee_call") or {}
    if (run.metadata.get("runtime_type") != "xiaox"
            or run.metadata.get("management_dispatch_sha256") != canonical_digest(params)):
        raise HTTPException(409, "原任务缺少正式岗位派工绑定")
    return run, params


async def _bound_order(request, params):
    try:
        source = params["input"]["management_source_ref"]
        rid = source["brief_id"]
        if source.get("kind") != "brief" or type(rid) is not int or not 0 < rid < 2**63:
            raise ValueError
    except (TypeError, KeyError, ValueError):
        raise HTTPException(422, "需要原 brief 记录标识") from None
    path = f"/api/admin/duty-graph/handoffs/brief/{rid}"
    detail = await _market(request, "GET", path)
    order = original_brief_order(detail, rid)
    if not order or canonical_digest(order["params"]) != canonical_digest(params):
        raise HTTPException(409, "原待办或版本已变化")
    return order, path, detail


async def admit_brief(request, body, principal):
    await _authorized(principal)
    order, path, detail = await _bound_order(request, body.get("params"))
    if canonical_digest(body) != canonical_digest(order):
        raise HTTPException(409, "原待办或版本已变化")
    prior, params = _original(principal, order["task_id"])
    key = _host_key(principal)
    if prior:
        if params != order["params"] or (detail.get("host_claim") or {}).get("host_key") != key:
            raise HTTPException(409, "已有任务无法与原交接核对，禁止重放")
        return order
    if detail.get("host_report") or detail.get("host_claim"):
        raise HTTPException(409, "已有接手或未知副作用，请核对原任务")
    claim = dict(host_key=key, source_record=detail["source_record"], version=detail["version"])
    claimed = await _market(request, "POST", path + "/claim", claim)
    if claimed.get("claimed") is not True or claimed.get("task_id") != order["task_id"]:
        raise HTTPException(409, "原待办接手尚未确认")
    await _authorized(principal)
    return order


@router.post("/api/agent/tasks/{task_id}/management-report")
async def report_brief(task_id: str, request: Request, principal: AgentPrincipal = Depends(require_agent_principal)):
    await _authorized(principal)
    run, params = _original(principal, task_id)
    if run is None:
        raise HTTPException(404, "原宿主任务不存在")
    order, path, detail = await _bound_order(request, params)
    if order["task_id"] != task_id:
        raise HTTPException(409, "原任务与市场版本不一致")
    return await _market(request, "POST", path + "/host-report", {
        "source_record": detail["source_record"], "version": detail["version"],
        "host_key": _host_key(principal),
        "report": dict(task_id=task_id, run_id=run.run_id, host_status=run.status),
    })
