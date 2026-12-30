"""Persistent server-side allowance for the existing public employee trial only."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from sqlalchemy import func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from modstore_server.api.deps import get_current_user
from modstore_server.api.rate_limiter import _client_ip
from modstore_server.db.billing import EmployeeTrialAttempt, EmployeeTrialBucket
from modstore_server.db.identity import User

_BEIJING = timezone(timedelta(hours=8))
# Reserve longer than the original 85-second model timeout. Old abandoned reservations
# recover after a bounded interval, and a late cancelled attempt cannot settle as success.
_RESERVATION_TTL = timedelta(minutes=5)
_MINUTE_LIMIT = 8


def trial_identity(
    request: Request, now: datetime | None = None
) -> tuple[str, int, str, str | None]:
    now = now or datetime.now(UTC)
    authorization = request.headers.get("authorization")
    if authorization is not None:
        user = get_current_user(authorization=authorization, request=request)
        if (
            not isinstance(user, User)
            or user.deleted_at
            or user.account_state
            in {
                "disabled",
                "deleted",
                "suspended",
                "blocked",
            }
        ):
            raise HTTPException(403, "账号不能使用在线体验")
        if (
            user.is_enterprise
            and user.enterprise_subject_id
            and user.enterprise_verified_at
            and user.enterprise_verification_sha256
        ):
            local = now.astimezone(_BEIJING)
            reset = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            material = f"enterprise:{user.id}:{local.date().isoformat()}"
            return (
                hashlib.sha256(material.encode()).hexdigest(),
                20,
                "enterprise",
                reset.isoformat(),
            )
        material = f"account:{user.id}"
    else:
        # Reuse the existing trusted-proxy client resolver. Never trust raw forwarding
        # headers or a client-supplied visitor id for a persistent entitlement.
        material = f"guest:{_client_ip(request)}"
    return hashlib.sha256(material.encode()).hexdigest(), 5, "guest", None


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None)


def _lock_bucket(db: Session, bucket: str) -> None:
    dialect = db.get_bind().dialect.name
    statement: sqlite.Insert | postgresql.Insert
    if dialect == "sqlite":
        statement = sqlite.insert(EmployeeTrialBucket)
    elif dialect == "postgresql":
        statement = postgresql.insert(EmployeeTrialBucket)
    else:
        raise HTTPException(503, "在线体验额度暂不可用")
    db.execute(statement.values(bucket_id=bucket).on_conflict_do_nothing())
    db.execute(
        select(EmployeeTrialBucket).where(EmployeeTrialBucket.bucket_id == bucket).with_for_update()
    ).scalar_one()


def _counts(db: Session, bucket: str, now: datetime) -> tuple[int, int]:
    active = db.scalar(
        select(func.count())
        .select_from(EmployeeTrialAttempt)
        .where(
            EmployeeTrialAttempt.bucket_id == bucket,
            (EmployeeTrialAttempt.state == "success")
            | (
                (EmployeeTrialAttempt.state == "reserved")
                & (EmployeeTrialAttempt.created_at > now - _RESERVATION_TTL)
            ),
        )
    )
    recent = db.scalar(
        select(func.count())
        .select_from(EmployeeTrialAttempt)
        .where(
            EmployeeTrialAttempt.bucket_id == bucket,
            EmployeeTrialAttempt.created_at > now - timedelta(minutes=1),
        )
    )
    return int(active or 0), int(recent or 0)


def quota_status(bind, identity, *, now: datetime | None = None) -> dict:
    bucket, limit, scope, reset = identity
    with Session(bind) as db:
        active, _ = _counts(db, bucket, _now(now))
    return {
        "limit": limit,
        "remaining": max(0, limit - active),
        "scope": scope,
        "reset_at": reset,
    }


def reserve_trial(bind, identity, operation_id: str | None, *, now: datetime | None = None) -> str:
    bucket, limit, _, _ = identity
    moment = _now(now)
    try:
        operation = str(UUID(operation_id)) if operation_id else str(uuid4())
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "体验请求标识无效") from None
    with Session(bind) as db, db.begin():
        _lock_bucket(db, bucket)
        previous = db.scalar(
            select(EmployeeTrialAttempt.id).where(
                EmployeeTrialAttempt.bucket_id == bucket,
                EmployeeTrialAttempt.operation_id == operation,
            )
        )
        if previous is not None:
            # No raw answer is retained in the entitlement ledger. Duplicate is explicit
            # and never starts another model request, including after an uncertain response.
            raise HTTPException(409, "该体验请求已受理，请勿重复提交")
        active, recent = _counts(db, bucket, moment)
        if active >= limit:
            raise HTTPException(429, "在线体验额度已用完")
        if recent >= _MINUTE_LIMIT:
            raise HTTPException(429, "在线体验请求过于频繁，请稍后再试")
        db.add(
            EmployeeTrialAttempt(
                bucket_id=bucket,
                operation_id=operation,
                state="reserved",
                created_at=moment,
            )
        )
    return operation


def finish_trial(
    bind, identity, operation: str, *, success: bool, now: datetime | None = None
) -> None:
    bucket = identity[0]
    with Session(bind) as db, db.begin():
        _lock_bucket(db, bucket)
        result = db.execute(
            update(EmployeeTrialAttempt)
            .where(
                EmployeeTrialAttempt.bucket_id == bucket,
                EmployeeTrialAttempt.operation_id == operation,
                EmployeeTrialAttempt.state == "reserved",
                EmployeeTrialAttempt.created_at > _now(now) - _RESERVATION_TTL,
            )
            .values(state="success" if success else "failed")
        )
        if success and cast(CursorResult[Any], result).rowcount != 1:
            raise HTTPException(503, "本轮体验未能确认完成")
