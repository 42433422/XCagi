"""Read-only, fail-closed release convergence evidence.

No source is inferred from a build number. Every source must report the exact
full Git SHA. Active purchased accounts and every installation they have ever
reported remain in the denominator; a missing/latest-failed receipt is a
blocker rather than an implicit deletion.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session

from modstore_server.db.delivery_commerce import UpdateInstallationReceipt
from modstore_server.deploy_context import health_payload
from modstore_server.standard_delivery_api import _purchased_plan_rows

SCHEMA = "release-convergence/v1"
DIGEST = re.compile(r"[0-9a-f]{64}")
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def _sha(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if FULL_SHA.fullmatch(text) else ""


def _alias(kind: str, value: Any) -> str:
    digest = hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()[:12]
    return f"{kind}-{digest}"


def _fetch_json(url: str) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if httpx.URL(url).host == "api.github.com":
        token = os.environ.get("XCMAX_GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), trust_env=False) as client:
        response = client.get(url, headers=headers)
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        raise TypeError("expected JSON object")
    return payload


def _fetch_text(url: str) -> str:
    with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), trust_env=False) as client:
        response = client.get(url, headers={"Accept": "text/yaml,text/plain"})
        response.raise_for_status()
        return response.text


def _feed_identity(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip() in {"buildSha", "productVersion", "releaseId"}:
            fields[key.strip()] = value.strip().strip("'\"")
    return {
        "git_sha": _sha(fields.get("buildSha")),
        "product_version": fields.get("productVersion", ""),
        "release_id": fields.get("releaseId", ""),
    }


def _source(name: str, reported_sha: Any, expected_sha: str, **details: Any) -> dict[str, Any]:
    git_sha = _sha(reported_sha)
    status = "matched" if git_sha == expected_sha else "unavailable" if not git_sha else "drifted"
    expected_release_id = str(details.pop("expected_release_id", "") or "")
    release_id = str(details.get("release_id") or "")
    if status == "matched" and expected_release_id and release_id != expected_release_id:
        status = "drifted" if release_id else "unavailable"
    version = details.pop("expected_version", None)
    if status == "matched" and version and details.get("product_version") != version:
        status = "drifted" if details.get("product_version") else "unavailable"
        details["reason"] = "product_version_mismatch"
    for key in ("artifact_sha256", "admin_console_sha256"):
        if key in details and not (
            isinstance(details[key], str) and DIGEST.fullmatch(details[key])
        ):
            details[key] = ""
            if status == "matched":
                status, details["reason"] = "unavailable", f"invalid_{key}"
    return {"name": name, "status": status, "git_sha": git_sha, **details}


def _remote_sources(
    expected_sha: str,
    expected_release_id: str,
    version: str,
    *,
    json_fetcher: Callable[[str], dict[str, Any]],
    text_fetcher: Callable[[str], str],
) -> list[dict[str, Any]]:
    configured = {
        "origin_main": os.environ.get(
            "XCMAX_ORIGIN_MAIN_API_URL",
            "https://api.github.com/repos/42433422/XCagi/commits/main",
        ),
        "fhd_production": os.environ.get("XCMAX_FHD_HEALTH_URL", ""),
        "desktop_stable_manifest": os.environ.get(
            "XCMAX_DESKTOP_MANIFEST_URL",
            "https://xiu-ci.com/releases/stable/manifest.json",
        ),
    }
    result: list[dict[str, Any]] = []
    for name, url in configured.items():
        if not url:
            result.append(_source(name, "", expected_sha, reason="endpoint_not_configured"))
            continue
        try:
            payload = json_fetcher(url)
            if name == "origin_main":
                result.append(_source(name, payload.get("sha"), expected_sha))
                continue
            fields = {
                "release_id": str(payload.get("release_id") or ""),
                "expected_release_id": expected_release_id,
                "expected_version": version,
                "product_version": payload.get("version"),
            }
            if name == "fhd_production":
                build, runtime = payload.get("build"), payload.get("runtime")
                if not isinstance(build, dict) or not isinstance(runtime, dict):
                    result.append(_source(name, "", expected_sha, reason="missing_health_identity"))
                    continue
                fields.update(
                    product_version=build.get("product_version"),
                    artifact_sha256=build.get("artifact_sha256"),
                    admin_console_git_sha=_sha(build.get("admin_console_git_sha")),
                    admin_console_sha256=build.get("admin_console_sha256"),
                )
            row = _source(name, payload.get("git_sha"), expected_sha, **fields)
            if name == "fhd_production" and row["status"] == "matched":
                ready = ("healthy",)
                if (
                    payload.get("status") not in ready
                    or runtime.get("status") not in ready
                    or runtime.get("blockers") != []
                ):
                    row.update(status="unavailable", reason="runtime_not_ready")
                elif (
                    build.get("git_sha") != expected_sha
                    or build.get("release_id") != expected_release_id
                    or row["admin_console_git_sha"] != expected_sha
                ):
                    row.update(status="drifted", reason="admin_build_mismatch")
            if name == "desktop_stable_manifest" and payload.get("release_ready") is not True:
                row.update(status="unavailable", reason="manifest_not_ready")
            result.append(row)
        except (httpx.HTTPError, OSError, TypeError, ValueError) as exc:
            result.append(_source(name, "", expected_sha, reason=type(exc).__name__))

    feed_urls = {
        "windows_stable_feed": os.environ.get(
            "XCMAX_WINDOWS_FEED_URL",
            "https://xiu-ci.com/releases/stable/enterprise/latest.yml",
        ),
        "macos_stable_feed": os.environ.get(
            "XCMAX_MACOS_FEED_URL",
            "https://xiu-ci.com/releases/stable/enterprise/latest-mac.yml",
        ),
    }
    for name, url in feed_urls.items():
        try:
            identity = _feed_identity(text_fetcher(url))
            result.append(
                _source(
                    name,
                    identity.pop("git_sha"),
                    expected_sha,
                    expected_release_id=expected_release_id,
                    expected_version=version,
                    **identity,
                )
            )
        except (httpx.HTTPError, OSError, TypeError, ValueError) as exc:
            result.append(_source(name, "", expected_sha, reason=type(exc).__name__))
    return result


def _installation_sources(
    db: Session, expected_sha: str, version: str, *, now: datetime
) -> tuple[list[dict[str, Any]], int]:
    user_ids = {
        int(row.user_id)
        for kind in ("permanent", "trial")
        for row in _purchased_plan_rows(db, kind)
    }
    required_ids = {
        value.strip()
        for value in re.split(r"[\s,;]+", os.environ.get("XCMAX_REQUIRED_INSTALLATION_IDS", ""))
        if value.strip()
    }
    if not user_ids and not required_ids:
        return [], 0
    receipts = db.query(UpdateInstallationReceipt).order_by(
        UpdateInstallationReceipt.reported_at.desc(), UpdateInstallationReceipt.id.desc()
    )
    latest_by_device: dict[tuple[int, str], UpdateInstallationReceipt] = {}
    for receipt_row in receipts:
        key = (
            int(receipt_row.user_id),
            str(receipt_row.installation_id or "").strip(),
        )
        if (
            not key[1]
            or key in latest_by_device
            or (key[0] not in user_ids and key[1] not in required_ids)
        ):
            continue
        latest_by_device[key] = receipt_row

    sources: list[dict[str, Any]] = []
    unreported = user_ids.copy()
    max_age_hours = max(1, int(os.environ.get("XCMAX_INSTALLATION_RECEIPT_MAX_AGE_HOURS", "24")))
    for (user_id, installation_id), receipt_row in latest_by_device.items():
        required = installation_id in required_ids
        if receipt_row.status == "revoked" and not required:
            continue
        unreported.discard(user_id)
        reported_at = (
            receipt_row.reported_at.replace(tzinfo=UTC) if receipt_row.reported_at else None
        )
        fresh = bool(reported_at and now - timedelta(hours=max_age_hours) <= reported_at <= now)
        reason = ""
        if receipt_row.status != "installed":
            reason = f"latest_receipt_{receipt_row.status}"
        elif (
            receipt_row.channel != "stable"
            or receipt_row.target_version != version
            or _sha(receipt_row.target_build_sha) != expected_sha
        ):
            reason = "installation_target_mismatch"
        elif not fresh:
            reason = "installation_receipt_stale_or_device_offline"
        sources.append(
            _source(
                _alias("device", installation_id),
                "" if reason else receipt_row.installed_build_sha,
                expected_sha,
                product_version=receipt_row.installed_version,
                expected_version=version,
                account_alias=_alias("account", user_id),
                platform=str(receipt_row.platform or ""),
                receipt_status=str(receipt_row.status or ""),
                reported_at=(
                    receipt_row.reported_at.isoformat() if receipt_row.reported_at else ""
                ),
                reason=reason,
            )
        )
    for user_id in sorted(unreported):
        sources.append(
            _source(
                _alias("account", user_id),
                "",
                expected_sha,
                reason="active_purchased_account_has_no_installation_receipt",
            )
        )
    reported_ids = {installation_id for _user_id, installation_id in latest_by_device}
    for installation_id in sorted(required_ids - reported_ids):
        sources.append(
            _source(
                _alias("device", installation_id),
                "",
                expected_sha,
                reason="required_installation_has_no_receipt",
            )
        )
    return sources, len(user_ids)


def build_release_convergence(
    db: Session,
    *,
    expected_sha: str | None = None,
    now: datetime | None = None,
    json_fetcher: Callable[[str], dict[str, Any]] = _fetch_json,
    text_fetcher: Callable[[str], str] = _fetch_text,
) -> dict[str, Any]:
    release_sha = _sha(expected_sha or os.environ.get("XCMAX_RELEASE_SHA"))
    version = os.environ.get("XCMAX_PRODUCT_VERSION", "").strip()
    if not release_sha or not re.fullmatch(r"[0-9]+(?:[.][0-9]+){2,3}", version):
        return {
            "schema": SCHEMA,
            "converged": False,
            "state": "unconfigured",
            "release_sha": "",
            "release_id": "",
            "blockers": [
                "release_version_not_configured" if release_sha else "release_sha_not_configured"
            ],
            "sources": [],
            "active_purchased_accounts": 0,
            "reported_installations": 0,
        }
    release_id = f"xcagi-{version}-{release_sha}"
    local = health_payload()
    sources = [
        _source(
            "modstore_production",
            local.get("git_sha"),
            release_sha,
            release_id=str(local.get("release_id") or ""),
            expected_release_id=release_id,
            artifact_sha256=local.get("artifact_sha256"),
        )
    ]
    sources.extend(
        _remote_sources(
            release_sha,
            release_id,
            version,
            json_fetcher=json_fetcher,
            text_fetcher=text_fetcher,
        )
    )
    if not os.environ.get("XCMAX_REQUIRED_INSTALLATION_IDS", "").strip():
        sources.append(
            _source(
                "required_installation_inventory",
                "",
                release_sha,
                reason="required_installation_inventory_not_configured",
            )
        )
    current = (now or datetime.now(UTC)).astimezone(UTC)
    installations, account_count = _installation_sources(db, release_sha, version, now=current)
    sources.extend(installations)
    blockers = [f"{row['name']}:{row['status']}" for row in sources if row["status"] != "matched"]
    converged = bool(sources) and not blockers
    return {
        "schema": SCHEMA,
        "converged": converged,
        "state": "converged" if converged else "drifted",
        "release_sha": release_sha,
        "release_id": release_id,
        "blockers": blockers,
        "sources": sources,
        "active_purchased_accounts": account_count,
        "reported_installations": sum(
            1
            for row in installations
            if str(row.get("name") or "").startswith("device-") and row.get("reported_at")
        ),
    }


__all__ = ["SCHEMA", "build_release_convergence"]
