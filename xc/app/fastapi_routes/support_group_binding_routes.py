"""Owner/admin-only business attribution, no chat transport access.

The verified directory resolver must be supplied by an already authorized
provider integration. Neither a nickname nor a caller-asserted group ID can
stand in for a provider observation. Missing integration fails closed.
"""
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.application.support_group_bindings import (
    BindingConflict, CustomerIdentity, SupportScope, VerifiedGroupReference,
    bind, list_active, revoke, validate_scope, bind_confirmed_name, list_confirmed_names, revoke_confirmed_name,
)
from app.db.models.user import User
from app.db.models.tenant import Tenant
from app.db.session import get_host_db
from app.fastapi_routes.xcmax_admin_auth import require_live_market_admin_session
from app.infrastructure.auth.dependencies import get_logged_in_user

router = APIRouter(prefix="/admin/support-groups")


@dataclass(frozen=True)
class ApprovedDirectoryEntry:
    """Server-observed display label and stable provider reference; not a grant."""

    reference: VerifiedGroupReference
    display_name: str


class GroupBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stable_group_id: str = Field(min_length=1, max_length=160)


class GroupRevocationRequest(GroupBindingRequest):
    expected_revision: StrictInt = Field(ge=1)


class ConfirmedNameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_name: str = Field(min_length=1, max_length=255)
    confirmed: StrictBool


class ConfirmedNameRevocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_name: str = Field(min_length=1, max_length=255)
    expected_revision: StrictInt = Field(ge=1)



def _server_scope(request: Request, db, owner_id: int):
    actor = get_logged_in_user(request)
    owner = db.get(User, owner_id)
    if owner is None or not owner.tenant_id or not owner.market_user_id or not actor.tenant_id:
        raise HTTPException(409, "正式企业身份尚未核实")
    scope = SupportScope(
        actor.tenant_id, actor.id,
        CustomerIdentity(owner.tenant_id, owner.id, owner.market_user_id),
    )
    try:
        validate_scope(db, scope)
    except BindingConflict as exc:
        raise HTTPException(403, "客服归属身份未核实") from exc
    return scope


def _confirmed_reference(request: Request, scope: SupportScope, stable_id: str):
    # The application composition root may install the authorized, read-only
    # group directory resolver; no default adapter or file/database fallback.
    resolver = getattr(request.app.state, "approved_support_group_resolver", None)
    if not callable(resolver):
        raise HTTPException(503, "未接通正规群标识验证入口")
    reference = resolver(scope.support_tenant_id, stable_id)
    if (not isinstance(reference, VerifiedGroupReference)
        or reference.provider != "wechat"
        or reference.stable_id != stable_id
        or reference.support_tenant_id != scope.support_tenant_id):
        raise HTTPException(404, "未确认该微信群的稳定标识")
    return reference


def _payload(row):
    return {"group_binding_id": row.id, "provider": row.provider,
            "stable_group_id": row.provider_group_id, "revision": row.revision,
            "active": row.active}


def _name_payload(row):
    return {"group_binding_id": row.id, "provider": "wechat", "group_name": row.group_name,
            "reference_method": "user_confirmed_name", "revision": row.revision, "active": row.active,
            "confirmed_by_actor_id": row.confirmed_by_actor_id, "confirmed_at": row.confirmed_at}


@router.post("/{owner_id}/confirmed-name")
def bind_support_group_name(request: Request, owner_id: int, payload: ConfirmedNameRequest):
    if denied := require_live_market_admin_session(request):
        return denied
    with get_host_db() as db:
        scope = _server_scope(request, db, owner_id)
        try:
            row = bind_confirmed_name(db, scope, payload.group_name, confirmed=payload.confirmed)
        except BindingConflict as exc:
            raise HTTPException(409, "群名归属未确认或与现有记录冲突") from exc
        return {"success": True, "group": _name_payload(row)}


@router.delete("/{owner_id}/confirmed-name")
def revoke_support_group_name(request: Request, owner_id: int, payload: ConfirmedNameRevocationRequest):
    if denied := require_live_market_admin_session(request):
        return denied
    with get_host_db() as db:
        scope = _server_scope(request, db, owner_id)
        try:
            changed = revoke_confirmed_name(db, scope, payload.group_name, expected_revision=payload.expected_revision)
        except BindingConflict as exc:
            raise HTTPException(403, "客服群名归属未核实") from exc
        if not changed:
            raise HTTPException(409, "群名归属已变化或不存在")
        return {"success": True, "revoked": True}


@router.get("/market-users/{market_user_id}/selection")
def select_support_group(request: Request, market_user_id: int):
    """Resolve the registered account by its canonical market identity, never username."""
    if denied := require_live_market_admin_session(request):
        return denied
    with get_host_db() as db:
        try:
            owner = db.scalars(select(User).where(User.market_user_id == market_user_id)).one_or_none()
        except MultipleResultsFound as exc:
            raise HTTPException(409, "正式企业账号关联不唯一") from exc
        if owner is None:
            raise HTTPException(409, "正式企业身份尚未核实")
        scope = _server_scope(request, db, owner.id)
        groups = list_active(db, scope)
        name_groups = list_confirmed_names(db, scope)
        tenant = db.get(Tenant, scope.customer.tenant_id)
        payload = {"success": True, "owner_id": owner.id,
                   "market_user_id": market_user_id, "customer_tenant_id": scope.customer.tenant_id,
                   "company_name": tenant.name if tenant else "",
                   "groups": [_payload(row) for row in groups],
                   "name_groups": [_name_payload(row) for row in name_groups],
                   "directory_available": False, "candidates": []}
        directory = getattr(request.app.state, "approved_support_group_directory", None)
        resolver = getattr(request.app.state, "approved_support_group_resolver", None)
        if not callable(directory) or not callable(resolver):
            return {**payload, "directory_message": "未接通正规群标识验证入口；不能用群昵称代替"}
        entries = directory(scope.support_tenant_id)
        # The provider must give a bounded, explicit metadata result. Do not
        # normalize arbitrary objects, group nicknames, or message/body fields.
        if not isinstance(entries, (list, tuple)) or len(entries) > 100:
            raise HTTPException(503, "正规群目录未返回有效元数据")
        seen = set()
        candidates = []
        for entry in entries:
            if not isinstance(entry, ApprovedDirectoryEntry):
                raise HTTPException(503, "正规群目录未返回有效元数据")
            reference = entry.reference
            if (not isinstance(reference, VerifiedGroupReference)
                or reference.provider != "wechat"
                or reference.support_tenant_id != scope.support_tenant_id
                or not isinstance(reference.stable_id, str)
                or not reference.stable_id.strip() or len(reference.stable_id) > 160
                or reference.stable_id.strip() != reference.stable_id
                or reference.stable_id in seen
                or not isinstance(entry.display_name, str)
                or not entry.display_name.strip() or len(entry.display_name) > 255):
                raise HTTPException(503, "正规群目录未返回有效元数据")
            seen.add(reference.stable_id)
            candidates.append({"stable_group_id": reference.stable_id,
                               "display_name": entry.display_name})
        return {**payload, "directory_available": True, "candidates": candidates}


@router.get("/{owner_id}")
def get_support_groups(request: Request, owner_id: int):
    if denied := require_live_market_admin_session(request):
        return denied
    with get_host_db() as db:
        scope = _server_scope(request, db, owner_id)
        try:
            groups = list_active(db, scope)
        except BindingConflict as exc:
            raise HTTPException(403, "客服归属身份未核实") from exc
        return {"success": True, "groups": [_payload(row) for row in groups],
                "name_groups": [_name_payload(row) for row in list_confirmed_names(db, scope)]}


@router.post("/{owner_id}")
def bind_support_group(request: Request, owner_id: int, payload: GroupBindingRequest):
    if denied := require_live_market_admin_session(request):
        return denied
    with get_host_db() as db:
        scope = _server_scope(request, db, owner_id)
        reference = _confirmed_reference(request, scope, payload.stable_group_id)
        try:
            row = bind(db, scope, reference)
        except BindingConflict as exc:
            raise HTTPException(409, "群归属身份不一致或关系冲突") from exc
        return {"success": True, "group": _payload(row)}


@router.delete("/{owner_id}")
def revoke_support_group(request: Request, owner_id: int, payload: GroupRevocationRequest):
    if denied := require_live_market_admin_session(request):
        return denied
    with get_host_db() as db:
        scope = _server_scope(request, db, owner_id)
        # Revocation concerns the existing business record only. It does not
        # require access to the now possibly disconnected group provider.
        reference = VerifiedGroupReference("wechat", payload.stable_group_id, scope.support_tenant_id)
        try:
            changed = revoke(db, scope, reference, expected_revision=payload.expected_revision)
        except BindingConflict as exc:
            raise HTTPException(403, "客服归属身份未核实") from exc
        if not changed:
            raise HTTPException(409, "群归属已变化或不存在")
        return {"success": True, "revoked": True}
