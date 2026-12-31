"""Existing security R2 duty: report verification status, not release admission."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from modstore_server.self_maintenance_gh_gateway import GhActionsDeploymentGateway
from modstore_server.self_maintenance_receipt_contract import DeploymentReceiptError


def inspect_clearance(sha: str, *, gateway=None) -> dict:
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("exact release SHA required")
    run_id = None
    try:
        if gateway is None:
            gateway = GhActionsDeploymentGateway.from_environment(
                repo_root=Path(os.environ.get("MODSTORE_SELF_MAINTENANCE_PROJECT_ROOT") or "/root/XCMAX"),
                ref="main",
            )
        if gateway.repository != "42433422/XCagi" or gateway.ref != "main":
            raise DeploymentReceiptError("release_security_identity_invalid")
        run_id = gateway.verified_security_run(sha)
    except DeploymentReceiptError as exc:
        # A failed signed-import run can have many causes. Do not guess a
        # missing secret vs invalid signature vs a genuine vulnerability.
        status = (
            "signed_report_unavailable"
            if str(exc) == "release_security_scan_unavailable"
            else "verification_unavailable"
        )
    else:
        if not isinstance(run_id, str) or not re.fullmatch(r"[1-9][0-9]*", run_id):
            raise ValueError("invalid original verifier run")
        status = "verified_security_report"
    return {
        "source": "official_release_security_verifier",
        "release_sha": sha,
        "status": status,
        "security_run_id": run_id,
        "release_authorized": False,
    }


def _todo_identity(receipt: dict) -> tuple[str, str, str, str]:
    sha = receipt["release_sha"]
    verified = receipt["status"] == "verified_security_report"
    owner = "deploy-release-officer" if verified else "security-secrets-guard"
    suffix = f"verified:{receipt['security_run_id']}" if verified else "request"
    ref = f"security-clearance:{sha}:{suffix}"
    note = (
        f"复核 {sha} 的原正式安全报告回执；必须独立复核原审批和发布门禁，不代表已批准发布。"
        if verified
        else f"核对 {sha} 的正式签名报告与验签配置；待指定受信签发人，确认全量报告、公开验签配置及原审核回执。"
             "签名/来源/审批/时间/门禁任一不符均阻断；真实已核实的不合格报告退回原研发工单，严禁自行签发。"
    )
    # Original enqueue_daily_brief_todos fingerprint, including its normalized
    # single task text. These fixed notes contain no bullets and are <400 chars.
    fingerprint = hashlib.sha256(f"daily_brief|{owner}|{ref}|{note}".encode("utf-8")).hexdigest()
    return owner, ref, note, fingerprint


def _validate_persisted_todo(receipt: dict, *, required: bool) -> bool:
    from sqlalchemy import or_
    from modstore_server.models import PendingBriefTask, get_session_factory

    owner, ref, note, fingerprint = _todo_identity(receipt)
    with get_session_factory()() as db:
        rows = db.query(PendingBriefTask).filter(or_(
            PendingBriefTask.source_ref == ref,
            PendingBriefTask.fingerprint == fingerprint,
        )).all()
        if not rows and not required:
            return False
        if len(rows) != 1:
            raise ValueError("original audit todo missing or ambiguous")
        row = rows[0]
        if (
            row.source_ref != ref or row.fingerprint != fingerprint
            or row.owner_employee_id != owner or row.source_kind != "daily_brief"
            or row.task_brief != note or row.status not in {"pending", "running", "done"}
        ):
            raise ValueError("original audit todo identity or state differs")
        try:
            stored = json.loads(row.payload_json)
        except (ValueError, TypeError):
            raise ValueError("original audit todo payload malformed") from None
        if not isinstance(stored, dict) or set(stored) != set(receipt):
            raise ValueError("original audit todo payload differs")
        # Missing and unverified are the same existing request. A later
        # observation may change between them, but never certify the report.
        if receipt["status"] != "verified_security_report":
            if stored["status"] not in ("signed_report_unavailable", "verification_unavailable"):
                raise ValueError("original audit request status differs")
            stored["status"] = receipt["status"]
        if stored["release_authorized"] is not False or stored != receipt:
            raise ValueError("original audit todo payload differs")
    return True


def _receipt(receipt: dict) -> dict:
    owner, ref, _, _ = _todo_identity(receipt)
    return {**receipt, "internal_todo": "recorded", "todo_owner": owner, "todo_reference": ref}


def record_clearance_followup(sha: str, *, inspect=inspect_clearance, enqueue=None) -> dict:
    from sqlalchemy.exc import IntegrityError
    from modstore_server.employee_autonomy_service import enqueue_daily_brief_todos

    receipt = inspect(sha)
    if not _validate_persisted_todo(receipt, required=False):
        owner, ref, note, _ = _todo_identity(receipt)
        enqueue = enqueue or enqueue_daily_brief_todos
        try:
            result = enqueue(
                owner_employee_id=owner, source_ref=ref, todo_markdown=note,
                payload=receipt,
            )
        except IntegrityError:
            # The original fingerprint unique key serializes competing inserts.
            # Do not retry the mutation, and never accept unrelated DB errors.
            _validate_persisted_todo(receipt, required=True)
        else:
            if not isinstance(result, dict) or result.get("ok") is not True or not (
                result.get("created") or result.get("skipped")
            ):
                raise RuntimeError("original internal security todo unavailable")
            _validate_persisted_todo(receipt, required=True)
    return _receipt(receipt)


def clearance_followup_readback(sha: str) -> dict:
    """Read the exact original durable task and live official verifier, without enqueue."""
    receipt = inspect_clearance(sha)
    _validate_persisted_todo(receipt, required=True)
    return _receipt(receipt)
