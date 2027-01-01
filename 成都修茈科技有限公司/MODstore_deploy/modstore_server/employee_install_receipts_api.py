"""Private employee installation observations, scoped to the authenticated market account.

The signed archive is verified once for an explicit administrator grant; it is
not installed, retained, published, or delivered by this endpoint. Reports
cannot grant access or prove remote execution. No device IDs or business data.
"""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID
import re
from zipfile import BadZipFile, ZipFile
from io import BytesIO

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from modstore_server.api.deps import get_current_user, get_db, require_admin
from modstore_server.customer_delivery_package import verify_delivery_package
from modstore_server.models import User
from modstore_server.models_cs import PrivateEmployeeInstallGrant, PrivateEmployeeInstallReceipt

router = APIRouter(prefix="/employee-install-receipts")
_MAX_BYTES = 16 * 1024 * 1024
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_SHA = re.compile(r"^[a-f0-9]{64}$")
_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")


class InstallObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt_id: UUID
    artifact_id: str = Field(pattern=_ID.pattern)
    installed_version: str = Field(max_length=64, pattern=_VERSION.pattern)
    package_sha256: str = Field(pattern=_SHA.pattern)
    stage: Literal["file_received", "installed", "install_failed", "uninstalled", "directory_visible", "opened", "first_used"]
    observed_at: datetime


def _ownership_rows():
    # Same repository-relative source as customer_delivery_versioned.assert_owner_source.
    # Do not consult mutable client directories or a cached app import path.
    root = Path(__file__).resolve().parents[3]
    host = root / ("xc" if (root / "xc").is_dir() else "FHD")
    document = json.loads((host / "config/customer_delivery.json").read_text(encoding="utf-8"))
    rows = document.get("deliveries")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid customer delivery SSOT")
    return rows


def _active_account(user: User) -> bool:
    return (
        isinstance(user, User)
        and user.deleted_at is None
        and str(user.account_state or "") not in {"deleted", "disabled", "suspended", "blocked"}
    )


def _owner_bound(user: User, artifact_id: str) -> bool:
    if (
        not _active_account(user)
        or user.is_admin
        or not user.is_enterprise
        or user.deleted_at is not None
    ):
        return False
    try:
        rows = _ownership_rows()
    except (ImportError, OSError, ValueError):
        raise HTTPException(503, "正式客户归属暂不可核验") from None
    matches = [
        row
        for row in rows
        if row.get("legacy_mod_id") == artifact_id and row.get("delivery_mode") == "private_mod"
    ]
    if len(matches) != 1:
        return False
    row = matches[0]
    return (
        type(row.get("market_user_id")) is int
        and row["market_user_id"] == int(user.id)
        and row.get("customer_account") == user.username
        and any(
            isinstance(node, dict) and node.get("id") == artifact_id
            for node in (row.get("tracks") or {}).get("employees", [])
        )
    )


def _grant_query(db: Session, user_id: int):
    return db.query(PrivateEmployeeInstallGrant).filter_by(user_id=user_id)


def _artifact(grant: PrivateEmployeeInstallGrant) -> dict:
    return {
        "artifact_id": grant.artifact_id,
        "installed_version": grant.version,
        "package_sha256": grant.package_sha256,
    }


def _data(data):
    return {"success": True, "data": data}


@router.post("/authorize/{market_user_id}")
async def authorize_employee_release(
    market_user_id: int,
    package: UploadFile = File(...),
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Register one exact signed, non-public release for an existing private customer."""
    if not _active_account(actor):
        raise HTTPException(403, "需要真实管理员账号")
    try:
        raw = await package.read(_MAX_BYTES + 1)
    finally:
        await package.close()
    return _authorize_verified_package(raw, market_user_id, actor, db)


class EncodedPackage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_base64: str = Field(min_length=1, max_length=4 * ((_MAX_BYTES + 2) // 3))


@router.post("/authorize/{market_user_id}/encoded")
def authorize_encoded_employee_release(
    market_user_id: int,
    body: EncodedPackage,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if not _active_account(actor):
        raise HTTPException(403, "需要真实管理员账号")
    try:
        raw = base64.b64decode(body.package_base64, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(422, "签名包编码无效") from None
    return _authorize_verified_package(raw, market_user_id, actor, db)


def _authorize_verified_package(raw: bytes, market_user_id: int, actor: User, db: Session):
    if not raw or len(raw) > _MAX_BYTES:
        raise HTTPException(413, "签名包大小无效")
    try:
        with ZipFile(BytesIO(raw)) as archive:
            if (
                len(archive.infolist()) > 2048
                or sum(i.file_size for i in archive.infolist()) > 64 * 1024 * 1024
            ):
                raise ValueError("package too large")
        verified = verify_delivery_package(raw)
    except (ValueError, BadZipFile, RuntimeError):
        raise HTTPException(409, "员工包未通过受信签名校验") from None
    manifest = verified["manifest"]
    aid, version, digest = (
        manifest.get("id"),
        manifest.get("version"),
        verified.get("package_sha256"),
    )
    if (
        not isinstance(aid, str)
        or not _ID.fullmatch(aid)
        or not isinstance(version, str)
        or not _VERSION.fullmatch(version)
        or len(version) > 64
        or not isinstance(digest, str)
        or not _SHA.fullmatch(digest)
        or manifest.get("artifact") != "employee_pack"
        or manifest.get("public_listing") is not False
        or not isinstance(manifest.get("employee"), dict)
        or manifest["employee"].get("id") != aid
        or any(
            manifest.get(key) is not None and (type(manifest[key]) is not int or manifest[key] != market_user_id)
            for key in ("owner_user_id", "delivery_owner_user_id")
        )
    ):
        raise HTTPException(409, "不是符合定向交付要求的唯一非公开员工包")
    user = db.query(User).filter_by(id=market_user_id).with_for_update().one_or_none()
    if user is None or not _owner_bound(user, aid):
        raise HTTPException(403, "该员工不属于已登记的目标企业账户")
    existing = (
        _grant_query(db, market_user_id).filter_by(artifact_id=aid, version=version).one_or_none()
    )
    if existing is not None:
        if existing.package_sha256 != digest:
            raise HTTPException(409, "同版授权已绑定另一摘要")
        return _data({"market_user_id": market_user_id, **_artifact(existing)})
    grant = PrivateEmployeeInstallGrant(
        user_id=market_user_id,
        artifact_id=aid,
        version=version,
        package_sha256=digest,
        administrator_id=int(actor.id),
    )
    db.add(grant)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        prior = (
            _grant_query(db, market_user_id)
            .filter_by(artifact_id=aid, version=version)
            .one_or_none()
        )
        if prior is None or prior.package_sha256 != digest:
            raise HTTPException(409, "同版授权发生冲突") from None
        grant = prior
    return _data({"market_user_id": market_user_id, **_artifact(grant)})


@router.get("/authorized")
def authorized_employee_releases(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not _active_account(user):
        raise HTTPException(403, "需要真实市场账号")
    return _data(
        {
            "market_user_id": user.id,
            "artifacts": [
                _artifact(g)
                for g in _grant_query(db, user.id).all()
                if _owner_bound(user, g.artifact_id)
            ],
        }
    )


def _observed_at(body: InstallObservation) -> str:
    if body.observed_at.tzinfo is None:
        raise HTTPException(422, "观测时间必须带时区")
    return body.observed_at.astimezone(UTC).isoformat()


@router.post("")
def record_employee_install(
    body: InstallObservation,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not _owner_bound(user, body.artifact_id):
        raise HTTPException(403, "当前市场账号没有该定制员工归属")
    grant = (
        _grant_query(db, user.id)
        .filter_by(
            artifact_id=body.artifact_id,
            version=body.installed_version,
            package_sha256=body.package_sha256,
        )
        .one_or_none()
    )
    if grant is None:
        raise HTTPException(403, "员工包版本或摘要不属于当前账号的正式授权")
    observed_at = _observed_at(body)
    receipt_id = str(body.receipt_id)
    query = db.query(PrivateEmployeeInstallReceipt).filter_by(
        user_id=user.id, receipt_id=receipt_id
    )

    def replay(prior):
        if (
            prior.grant_id != grant.id
            or prior.stage != body.stage
            or prior.observed_at != observed_at
        ):
            raise HTTPException(409, "同一回执标识不可用于不同内容")
        return _data(
            {
                "receipt_id": receipt_id,
                "verification_status": "pending_verification",
                "replayed": True,
            }
        )

    prior = query.one_or_none()
    if prior:
        return replay(prior)
    db.add(
        PrivateEmployeeInstallReceipt(
            user_id=user.id,
            grant_id=grant.id,
            receipt_id=receipt_id,
            stage=body.stage,
            observed_at=observed_at,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        prior = query.one_or_none()
        if not prior:
            raise HTTPException(409, "写入回执发生冲突") from None
        return replay(prior)
    return _data(
        {"receipt_id": receipt_id, "verification_status": "pending_verification", "replayed": False}
    )


@router.get("/{market_user_id}")
def admin_employee_install_receipts(
    market_user_id: int,
    after: int = 0,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if not _active_account(admin):
        raise HTTPException(403, "需要真实管理员账号")
    if not 0 <= after <= 2_147_483_647:
        raise HTTPException(422, "游标不合法")
    if db.query(User).filter_by(id=market_user_id).one_or_none() is None:
        raise HTTPException(404, "账号不存在")
    rows = (
        db.query(PrivateEmployeeInstallReceipt, PrivateEmployeeInstallGrant)
        .join(
            PrivateEmployeeInstallGrant,
            PrivateEmployeeInstallGrant.id == PrivateEmployeeInstallReceipt.grant_id,
        )
        .filter(
            PrivateEmployeeInstallReceipt.user_id == market_user_id,
            PrivateEmployeeInstallGrant.user_id == market_user_id,
            PrivateEmployeeInstallReceipt.id > after,
        )
        .order_by(PrivateEmployeeInstallReceipt.id)
        .limit(101)
        .all()
    )
    return _data(
        {
            "market_user_id": market_user_id,
            "receipts": [
                {
                    "market_user_id": market_user_id,
                    **_artifact(g),
                    "receipt_id": r.receipt_id,
                    "stage": r.stage,
                    "observed_at": r.observed_at,
                    "received_at": r.received_at.replace(tzinfo=UTC).isoformat(),
                    "verification_status": "pending_verification",
                }
                for r, g in rows[:100]
            ],
            "next_after": rows[99][0].id if len(rows) > 100 else None,
        }
    )
