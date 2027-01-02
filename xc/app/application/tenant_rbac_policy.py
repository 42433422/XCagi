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


def company_identity_for(
    user: User,
    *,
    session_row=None,
    execution_tenant_id: str | None = None,
    fallback_company_name: str = "",
) -> dict:
    """Canonical company identity and data scope derived purely from user and session fields.

    Derived without extra SQL from already-loaded ``users``/``sessions`` columns so
    creation and single-query revalidation produce identical sealed mappings, and
    minimal schemas without a ``tenants`` table keep working. HTTP, background workers
    and delegated child employees all read this sealed mapping instead of guessing
    company membership from local context keys. Tool permissions remain enforced live
    per call via ``login_permissions`` / ``has_permission``.
    """
    from app.infrastructure.auth.tenant_context import is_platform_admin

    membership_tenant = getattr(user, "tenant_id", None) or getattr(session_row, "tenant_id", None)
    company_id = (
        str(int(membership_tenant))
        if str(membership_tenant or "").strip().isdigit() and int(membership_tenant) > 0
        else ""
    )
    exec_tenant = (
        execution_tenant_id
        if execution_tenant_id is not None and str(execution_tenant_id).strip()
        else membership_tenant
    )
    exec_company_id = (
        str(int(exec_tenant))
        if str(exec_tenant or "").strip().isdigit() and int(exec_tenant) > 0
        else ""
    )
    company_name = str(getattr(session_row, "company_brand", None) or "").strip() or str(
        fallback_company_name or ""
    ).strip()

    account_kind = str(getattr(session_row, "account_kind", "") or "").strip().lower()
    if account_kind not in {"admin", "enterprise", "personal"}:
        from app.application.session_account_meta import derive_account_kind_from_user

        account_kind = derive_account_kind_from_user(
            tier=getattr(user, "tier", None),
            market_is_admin=bool(getattr(session_row, "market_is_admin", False)),
            market_is_enterprise=bool(getattr(session_row, "market_is_enterprise", False)),
        )

    if is_platform_admin(user) and not company_id:
        scope_kind = "platform"
        data_scope = {"scope": "platform", "tenant_id": None}
    elif company_id or exec_company_id:
        scope_kind = "company"
        data_scope = {"scope": "company", "tenant_id": int(exec_company_id or company_id)}
    else:
        scope_kind = "personal"
        data_scope = {"scope": "personal", "tenant_id": None}

    return {
        "schema": "xcagi.company-identity.v1",
        "user_id": str(user.id),
        "company_id": company_id,
        "company_name": company_name,
        "account_kind": account_kind,
        "scope_kind": scope_kind,
        "data_scope": data_scope,
    }
