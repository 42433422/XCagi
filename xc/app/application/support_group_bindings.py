"""Internal support attribution, separate from reception/access permissions.

No transport adapter or public endpoint is supplied by this module. Callers must
provide server-authenticated, live support scope and an independently confirmed
stable group reference from an approved provider. Display names are not identity.
Administrator-confirmed names are a separate business note, never a transport grant.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.db.models.support_group_binding import SupportGroupBinding, SupportGroupNameBinding
from app.db.models.tenant import Tenant
from app.db.models.user import User


class BindingConflict(ValueError):
    pass


@dataclass(frozen=True)
class CustomerIdentity:
    tenant_id: int
    owner_id: int
    market_user_id: int


@dataclass(frozen=True)
class SupportScope:
    support_tenant_id: int
    actor_id: int
    customer: CustomerIdentity


@dataclass(frozen=True)
class VerifiedGroupReference:
    provider: str
    stable_id: str
    support_tenant_id: int


def validate_scope(db, scope: SupportScope):
    identity = scope.customer
    if scope.support_tenant_id <= 0 or scope.actor_id <= 0:
        raise BindingConflict("Unverified support scope")
    support_tenant = db.get(Tenant, scope.support_tenant_id)
    support_actor = db.get(User, scope.actor_id)
    if (support_tenant is None or not support_tenant.is_active
        or support_tenant.owner_user_id != scope.actor_id
        or support_actor is None or not support_actor.is_active
        or support_actor.tenant_id != scope.support_tenant_id
        or support_actor.tier != "admin"):
        raise BindingConflict("Support owner identity unavailable")
    tenant = db.get(Tenant, identity.tenant_id)
    owner = db.get(User, identity.owner_id)
    if (tenant is None or not tenant.is_active or tenant.owner_user_id != identity.owner_id
        or owner is None or not owner.is_active or owner.tenant_id != identity.tenant_id
        or owner.market_user_id != identity.market_user_id or owner.tier != "enterprise"
        or not identity.market_user_id):
        raise BindingConflict("Enterprise customer identity unavailable")
    return identity


def _validate(db, scope: SupportScope, group: VerifiedGroupReference):
    identity = validate_scope(db, scope)
    if (scope.support_tenant_id != group.support_tenant_id
        or group.provider != "wechat" or not group.stable_id
        or len(group.stable_id) > 160 or group.stable_id.strip() != group.stable_id):
        raise BindingConflict("Unverified group reference")
    return identity


def _identity_filter(scope, group):
    return (
        SupportGroupBinding.support_tenant_id == scope.support_tenant_id,
        SupportGroupBinding.provider == group.provider,
        SupportGroupBinding.provider_group_id == group.stable_id,
    )


def _customer_filter(identity):
    return (
        SupportGroupBinding.customer_tenant_id == identity.tenant_id,
        SupportGroupBinding.customer_owner_id == identity.owner_id,
        SupportGroupBinding.market_user_id == identity.market_user_id,
    )


def bind(db, scope, group):
    """Return the existing/minted binding, never implicitly move it to another customer."""
    identity = _validate(db, scope, group)
    lookup = select(SupportGroupBinding).where(*_identity_filter(scope, group))
    row = db.scalars(lookup).one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                row = SupportGroupBinding(
                    support_tenant_id=scope.support_tenant_id,
                    provider=group.provider, provider_group_id=group.stable_id,
                    customer_tenant_id=identity.tenant_id,
                    customer_owner_id=identity.owner_id, market_user_id=identity.market_user_id,
                    active=True, revision=1,
                )
                db.add(row)
                db.flush()
        except IntegrityError:
            row = db.scalars(lookup).one_or_none()
            if row is None:
                raise
    if (row.customer_tenant_id, row.customer_owner_id, row.market_user_id) != (
        identity.tenant_id, identity.owner_id, identity.market_user_id,
    ):
        raise BindingConflict("Group belongs to another company; no implicit transfer")
    if not row.active:
        raise BindingConflict("Revoked relationship requires explicit reassessment")
    return row


def revoke(db, scope, group, *, expected_revision: int) -> bool:
    """CAS revocation; stale operators cannot revoke a later relationship."""
    identity = _validate(db, scope, group)
    if type(expected_revision) is not int or expected_revision < 1:
        return False
    result = db.execute(update(SupportGroupBinding).where(
        *_identity_filter(scope, group), *_customer_filter(identity),
        SupportGroupBinding.revision == expected_revision,
        SupportGroupBinding.active.is_(True),
    ).values(active=False, revision=expected_revision + 1))
    return result.rowcount == 1


def list_active(db, scope):
    """No global listing: live caller's customer and verified support scope only."""
    identity = validate_scope(db, scope)
    return tuple(db.scalars(select(SupportGroupBinding).where(
        SupportGroupBinding.support_tenant_id == scope.support_tenant_id,
        *_customer_filter(identity), SupportGroupBinding.active.is_(True),
    )).all())

def _confirmed_name(name: str) -> str:
    if (not isinstance(name, str) or not name or len(name) > 255 or name.strip() != name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise BindingConflict("Exact full group display name required")
    return name


def _name_scope(scope, name):
    return (
        SupportGroupNameBinding.support_tenant_id == scope.support_tenant_id,
        SupportGroupNameBinding.provider == "wechat",
        SupportGroupNameBinding.group_name == name,
    )


def _name_customer(identity):
    return (
        SupportGroupNameBinding.customer_tenant_id == identity.tenant_id,
        SupportGroupNameBinding.customer_owner_id == identity.owner_id,
        SupportGroupNameBinding.market_user_id == identity.market_user_id,
    )


def bind_confirmed_name(db, scope, name, *, confirmed: bool):
    """Store a business note only; never construct a VerifiedGroupReference."""
    identity = validate_scope(db, scope)
    if confirmed is not True:
        raise BindingConflict("Explicit administrator confirmation required")
    name = _confirmed_name(name)
    lookup = select(SupportGroupNameBinding).where(*_name_scope(scope, name))
    row = db.scalars(lookup).one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                row = SupportGroupNameBinding(
                    support_tenant_id=scope.support_tenant_id, provider="wechat", group_name=name,
                    customer_tenant_id=identity.tenant_id, customer_owner_id=identity.owner_id,
                    market_user_id=identity.market_user_id, confirmed_by_actor_id=scope.actor_id,
                    confirmed_at=datetime.now(timezone.utc).isoformat(), active=True, revision=1,
                )
                db.add(row)
                db.flush()
        except IntegrityError:
            row = db.scalars(lookup).one_or_none()
            if row is None:
                raise
    if (row.customer_tenant_id, row.customer_owner_id, row.market_user_id) != (
        identity.tenant_id, identity.owner_id, identity.market_user_id,
    ):
        raise BindingConflict("Name is already attributed to a different company")
    if not row.active:
        raise BindingConflict("Revoked name note requires explicit reassessment")
    return row


def list_confirmed_names(db, scope):
    identity = validate_scope(db, scope)
    return tuple(db.scalars(select(SupportGroupNameBinding).where(
        SupportGroupNameBinding.support_tenant_id == scope.support_tenant_id,
        *_name_customer(identity), SupportGroupNameBinding.active.is_(True),
    )).all())


def revoke_confirmed_name(db, scope, name, *, expected_revision: int) -> bool:
    identity = validate_scope(db, scope)
    name = _confirmed_name(name)
    if type(expected_revision) is not int or expected_revision < 1:
        return False
    result = db.execute(update(SupportGroupNameBinding).where(
        *_name_scope(scope, name), *_name_customer(identity),
        SupportGroupNameBinding.revision == expected_revision,
        SupportGroupNameBinding.active.is_(True),
    ).values(active=False, revision=expected_revision + 1))
    return result.rowcount == 1


@dataclass(frozen=True)
class VerifiedNameObservation:
    provider: str
    display_name: str
    support_tenant_id: int
    is_group: bool


def unique_confirmed_name_observation(name: str, observations: list[VerifiedNameObservation],
                                      *, support_tenant_id: int) -> bool:
    """Only a conservative preflight predicate, never chat authorization.

    Callers must independently use the existing authorized ordinary-WeChat
    directory and existing recipient permissions. Duplicate, absent, renamed,
    or unverified directory entries never select a target.
    """
    name = _confirmed_name(name)
    if not isinstance(observations, list) or support_tenant_id < 1:
        return False
    if any(not isinstance(item, VerifiedNameObservation)
        or item.support_tenant_id != support_tenant_id or item.provider != "wechat"
        or item.is_group is not True or not isinstance(item.display_name, str)
        for item in observations):
        return False
    return sum(item.display_name == name for item in observations) == 1
