"""XCmax 管理端客户私有交付只读投影。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/xcmax", tags=["xcmax-admin", "private-delivery"])


@router.get("/admin/market/users/{user_id}/private-delivery/employees", response_model=None)
async def admin_list_custom_employees(request: Request, user_id: int):
    """管理端可发送的定制员工包列表（本机已安装）及已发送记录。"""
    from app.fastapi_routes.xcmax_admin import _require_market_admin_session

    gate = _require_market_admin_session(request)
    if gate is not None:
        return gate
    from app.application.admin_custom_employee_delivery import (
        _employee_node_id,
        installed_custom_employee_packs,
        list_admin_employee_assignments,
    )

    from app.application.private_mod_delivery_state import account_projects, account_scope

    if user_id <= 0:
        return JSONResponse(status_code=400, content={"success": False, "detail": "无效的市场用户 id"})
    # 用户名可能被复用。只按目标 ID 读取，不使用账号名称回退。
    try:
        assignments = list_admin_employee_assignments(user_id, strict=True)
    except (OSError, ValueError):
        return JSONResponse(status_code=503, content={"success": False, "detail": "定制员工交付回执不可读"})
    packs = installed_custom_employee_packs()
    by_id = {pack["id"]: pack for pack in packs}
    sent = {row["mod_id"]: row for row in assignments if row.get("mod_id")}
    # 发送记录在推进节点之前写入，不能把它本身当作已完成回执。
    try:
        projects = account_projects(account_scope(user_id), list(sent), strict=True) if sent else []
    except (OSError, ValueError):
        return JSONResponse(status_code=503, content={"success": False, "detail": "定制员工交付状态不可读"})
    if sent:
        for project in projects:
            mid = project.get("mod_id")
            if mid not in sent:
                continue
            track = (project.get("tracks") or {}).get("employees") or {}
            record = sent[mid]
            record["delivery_status"] = "unknown"
            completion = record.get("completion")
            node_id = record.get("employee_id")
            if not isinstance(completion, dict) or not isinstance(node_id, str) or not node_id:
                continue
            if (
                not record.get("attempt_id") or not record.get("version")
                or not completion.get("completed_at") or completion.get("status") != "delivered"
                or any(completion.get(key) != record.get(key)
                       for key in ("attempt_id", "market_user_id", "mod_id", "employee_id", "version", "payload_sha256"))
            ):
                continue
            if mid in by_id and _employee_node_id(by_id[mid], mid) != node_id:
                continue
            node = (track.get("nodes") or {}).get(node_id) or {}
            record["delivery_status"] = node.get("status") or "unknown"
    employees = []
    for pack in packs:
        mid = str(pack.get("id") or "")
        employees.append({**pack, "sent": mid in sent, "sent_record": sent.get(mid)})
    return {
        "success": True,
        "data": {
            "market_user_id": user_id,
            "employees": employees,
            "assignments": assignments,
        },
    }


@router.post("/admin/market/users/{user_id}/private-delivery/send-employee", response_model=None)
async def admin_send_custom_employee(request: Request, user_id: int):
    """管理端直接把本机已安装的定制员工发送给目标账号。"""
    from app.fastapi_routes.xcmax_admin_auth import (
        admin_approver_from_session, require_live_market_admin_session,
    )

    gate = require_live_market_admin_session(request)
    if gate is not None:
        return gate
    from app.application.admin_custom_employee_delivery import send_custom_employee

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if "sent_by" in body:
        return JSONResponse(status_code=400, content={"success": False, "detail": "发送人必须由管理员会话确定"})
    actor = admin_approver_from_session(request)
    if not actor:
        return JSONResponse(status_code=403, content={"success": False, "detail": "无法核验管理员发送人"})
    mod_id = str(body.get("mod_id") or "").strip()
    if not mod_id:
        return JSONResponse(status_code=400, content={"success": False, "detail": "缺少定制员工 id"})
    try:
        result = send_custom_employee(
            user_id,
            mod_id,
            username=str(body.get("username") or "").strip(),
            note=str(body.get("note") or "").strip(),
            sent_by=actor,
            expected_version=str(body.get("expected_version") or ""),
            expected_payload_sha256=str(body.get("expected_payload_sha256") or ""),
        )
    except LookupError as exc:
        return JSONResponse(status_code=404, content={"success": False, "detail": str(exc)})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"success": False, "detail": str(exc)})
    return {"success": True, "data": result}


@router.get("/admin/market/users/{user_id}/private-delivery", response_model=None)
async def admin_get_user_private_delivery(request: Request, user_id: int):
    """管理端查看客户私有 Mod 的双轨交付状态与确认/返工记录。"""
    from app.fastapi_routes.xcmax_admin import (
        _clean_string_list,
        _market_admin_proxy,
        _require_market_admin_session,
    )

    gate = _require_market_admin_session(request)
    if gate is not None:
        return gate
    from app.application.private_mod_delivery_app import (
        HAPPY_PATH,
        STAGE_LABELS,
        STAGES,
        TRACKS,
        account_projects,
        account_scope,
        attach_track_nodes,
        load_stage_flow_from_ssot,
        overall_status,
        stage_label,
    )
    from app.mod_sdk.customer_delivery import (
        delivery_for_account_custom_mod,
        track_nodes_for_custom_mod,
    )
    from app.application.admin_custom_employee_delivery import assigned_custom_mod_ids

    upstream = await _market_admin_proxy(request, "GET", f"/api/admin/users/{user_id}/mods")
    if isinstance(upstream, JSONResponse):
        return upstream
    raw_data = upstream.get("data") if isinstance(upstream, dict) else {}
    raw_mod_ids = (upstream.get("mod_ids") if isinstance(upstream, dict) else None) or (
        raw_data.get("mod_ids") if isinstance(raw_data, dict) else None
    )
    username = str(request.query_params.get("username") or "").strip()
    entitled_mod_ids = sorted(
        set(_clean_string_list(raw_mod_ids)) | assigned_custom_mod_ids(user_id, username)
    )
    read_only = False
    # 口径：管理端只看「定制清单」（customer_delivery.legacy_mod_id），行业包不算交付项目
    custom_deliveries: dict[str, dict[str, Any]] = {}
    for mod_id in entitled_mod_ids:
        delivery = delivery_for_account_custom_mod(mod_id)
        if delivery:
            custom_deliveries[mod_id] = delivery
    names = {
        mod_id: str(row.get("customer_brand") or row.get("customer_name") or mod_id).strip()
        for mod_id, row in custom_deliveries.items()
    }
    projects = []
    for project in account_projects(account_scope(user_id), list(custom_deliveries), names=names):
        mod_id = str(project.get("mod_id") or "")
        status = overall_status(project)
        delivery = custom_deliveries.get(mod_id, {})
        projects.append(
            {
                **project,
                "name": str(project.get("name") or names.get(mod_id, mod_id)),
                "customer_name": str(delivery.get("customer_name") or "").strip(),
                "industry_id": str(delivery.get("industry_id") or "").strip(),
                "track_nodes": attach_track_nodes(project, track_nodes_for_custom_mod(mod_id)),
                "overall_status": status,
                "overall_label": {
                    "production": "制作中",
                    "testing": "测试中",
                    "rework": "返工中",
                    "acceptance": "验收中",
                    "partial": "部分交付",
                    "delivered": "私有 Mod 已交付",
                }.get(status, "制作中"),
                "stage_labels": {
                    track: {stage: stage_label(track, stage) for stage in STAGES}
                    for track in TRACKS
                },
            }
        )
    return {
        "success": True,
        "data": {
            "market_user_id": user_id,
            "projects": projects,
            "tracks": TRACKS,
            "stages": STAGES,
            "happy_path": list(HAPPY_PATH),
            "stage_flow": load_stage_flow_from_ssot(),
            "stage_labels": STAGE_LABELS,
            "excluded_mod_ids": [m for m in entitled_mod_ids if m not in custom_deliveries],
            "read_only": read_only,
        },
    }


@router.get("/admin/market/users/{user_id}/private-delivery/employee-install-receipts", response_model=None)
async def admin_get_employee_install_receipts(request: Request, user_id: int, after: int = 0):
    from app.fastapi_routes.xcmax_admin import _market_admin_proxy
    from app.fastapi_routes.xcmax_admin_auth import require_live_market_admin_session
    from app.fastapi_routes.admin_control.backends import bound_market_authorization

    gate = require_live_market_admin_session(request)
    if gate is not None:
        return gate
    authorization = await bound_market_authorization(request)
    if not authorization:
        return JSONResponse(status_code=401, content={"success": False, "detail": "管理员市场会话无效"})
    return await _market_admin_proxy(
        request, "GET", f"/api/customer-service/employee-install-receipts/{user_id}?after={after}",
        authorization_override=authorization,
    )


@router.post("/admin/market/users/{user_id}/private-delivery/employee-install-receipts/authorize", response_model=None)
async def admin_authorize_employee_install_receipts(request: Request, user_id: int):
    """Register a signed package fingerprint, not an installation or customer delivery."""
    from app.fastapi_routes.xcmax_admin import _market_admin_proxy
    from app.fastapi_routes.xcmax_admin_auth import require_live_market_admin_session
    from app.fastapi_routes.admin_control.backends import bound_market_authorization

    gate = require_live_market_admin_session(request)
    if gate is not None:
        return gate
    limit = 4 * ((16 * 1024 * 1024 + 2) // 3)
    # Bound bytes before decoding JSON; the market checks the archive independently.
    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > limit + 256:
            return JSONResponse(status_code=413, content={"success": False, "detail": "签名包大小无效"})
        chunks.extend(chunk)
    import json
    try:
        body = json.loads(chunks)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(status_code=422, content={"success": False, "detail": "签名包编码无效"})
    if (
        not isinstance(body, dict) or set(body) != {"package_base64"}
        or not isinstance(body["package_base64"], str) or not 0 < len(body["package_base64"]) <= limit
    ):
        return JSONResponse(status_code=422, content={"success": False, "detail": "签名包编码无效"})
    authorization = await bound_market_authorization(request)
    if not authorization:
        return JSONResponse(status_code=401, content={"success": False, "detail": "管理员市场会话无效"})
    return await _market_admin_proxy(
        request, "POST", f"/api/customer-service/employee-install-receipts/authorize/{user_id}/encoded",
        json_body=body, authorization_override=authorization,
    )
