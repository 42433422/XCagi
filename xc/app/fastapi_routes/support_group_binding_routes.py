"""Owner/admin-only business attribution, no chat transport access.

The verified directory resolver must be supplied by an already authorized
provider integration. Neither a nickname nor a caller-asserted group ID can
stand in for a provider observation. Missing integration fails closed.
"""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.application.support_group_bindings import (
    BindingConflict, CustomerIdentity, SupportScope, VerifiedGroupReference,
    bind, list_active, revoke, validate_scope,
)
from app.db.models.user import User
from app.db.session import get_host_db
from app.fastapi_routes.xcmax_admin_auth import require_live_market_admin_session
from app.infrastructure.auth.dependencies import get_logged_in_user

router = APIRouter(prefix="/admin/support-groups")


class GroupBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stable_group_id: str = Field(min_length=1, max_length=160)


class GroupRevocationRequest(GroupBindingRequest):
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
        return {"success": True, "groups": [_payload(row) for row in groups]}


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
