"""Tenant role capabilities are a deliberately small subset of host permissions."""

from __future__ import annotations

from app.db.models.permission import MES_PERMISSIONS, Permission, Role
from app.db.models.tenant import Tenant
from app.db.models.user import User
from app.db.session import get_host_db

# These API families enforce the authenticated user id on every resource and
# tenant scope on writes. Other legacy business permissions are not grantable
# until their route-level authorization has the same guarantee.
TENANT_PERMISSION_CODES = frozenset(
    {
        *MES_PERMISSIONS,
        "tenant.manage_roles",
        "scm.plan.view",
        "tool.purchase.query_orders",
        "tool.purchase.create_order",
        "model_payment.refund",
        "elt.read",
        "elt.template.manage",
        "elt.execute",
        "elt.rollback",
        "elt.target.manage",
        "project.view",
        "project.edit",
        "customer.view",
        "qms.view",
        "qms.edit",
    }
)


def is_tenant_role(role_name: str) -> bool:
    return str(role_name or "").startswith("tenant:")


def role_belongs_to_user(role_name: str, tenant_id: int | None) -> bool:
    if not is_tenant_role(role_name):
        return True
    parts = role_name.split(":", 2)
    return len(parts) == 3 and tenant_id is not None and parts[1] == str(tenant_id)


def active_owner(db, user: User, tenant_id: int) -> bool:
    if not user or not user.id or not tenant_id or user.tenant_id != tenant_id:
        return False
    tenant = db.get(Tenant, tenant_id)
    return bool(tenant and tenant.is_active and tenant.owner_user_id == user.id)


def owner_permission_for_user(user: User) -> bool:
    if not user.market_user_id:
        return False
    with get_host_db() as db:
        return active_owner(db, user, user.tenant_id)


def login_permissions(db, user: User) -> list[str]:
    if user.role == "admin" and user.tier == "admin" and user.tenant_id is None:
        perms = db.query(Permission).all()
        return [p.code for p in perms]

    role = db.query(Role).filter(Role.name == user.role).first()
    codes = [p.code for p in role.permissions] if role else []
    if is_tenant_role(user.role):
        codes = (
            [code for code in codes if code in TENANT_PERMISSION_CODES]
            if role_belongs_to_user(user.role, user.tenant_id)
            else []
        )
    if owner_permission_for_user(user) and "tenant.manage_roles" not in codes:
        codes.append("tenant.manage_roles")
    return codes
