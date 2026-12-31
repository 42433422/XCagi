"""Discover and apply only the current workspace's authorized package update."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import HTTPException, Request

from app.application.mod_store.protocols import CatalogInstall, Payload
from app.application.mod_store.schemas import ModStoreInstallResult, ModStoreUpdatesResponse

from .packages import safe_catalog_download_path


def _verified_public_global(install: Payload) -> bool:
    """Owner binding alone does not make a signed public global Mod private.

    Older public installs also retain their acquiring owner's scope. Read only
    the already verified signed manifest; ambiguous/private receipts stay
    private and can never fall back to a same-named public item.
    """
    from app.mod_sdk.runtime_frontend import _verified_file

    if install.get("signature_verified") is not True:
        return False
    try:
        manifest = json.loads(_verified_file(install, "manifest.json"))
    except (HTTPException, ValueError, TypeError):
        return False
    return bool(
        isinstance(manifest, dict)
        and manifest.get("id") == install.get("mod_id")
        and manifest.get("version") == install.get("package_version")
        and manifest.get("scope") == "global"
        and manifest.get("public_listing") is True
        and str(manifest.get("artifact") or "mod").lower() == "mod"
        and str(manifest.get("visibility") or "").lower()
        not in {"private", "customer", "internal"}
        and not any(
            manifest.get(key)
            for key in (
                "customer_account",
                "account_mod_id",
                "owner_id",
                "owner_user_id",
                "customer_id",
                "tenant_id",
                "entitlement_mod_id",
                "required_entitlement_mod_ids",
            )
        )
    )


class UpdateCoordinator:
    def __init__(
        self,
        *,
        installed: Callable[[], dict[str, Payload]],
        packages: Callable[[], AsyncIterator[Payload]],
        install: CatalogInstall,
        payload: Callable[[Request], Awaitable[dict[str, str]]],
        split: Callable[[str], tuple[str, str]],
        text: Callable[[object], str],
    ) -> None:
        self._installed = installed
        self._packages = packages
        self._install = install
        self._payload = payload
        self._split = split
        self._text = text

    async def apply(self, request: Request) -> ModStoreInstallResult:
        from app.application.tenant_workspace_prefs import resolve_workspace_owner_id
        from app.infrastructure.auth.dependencies import get_logged_in_user

        user = get_logged_in_user(request)
        owner = resolve_workspace_owner_id(request, user)
        if not owner:
            raise HTTPException(status_code=401, detail="无法确定当前工作空间")
        payload = await self._payload(request)
        parsed_id, parsed_version = self._split(payload.get("package_file") or "")
        pkg_id = self._text(payload.get("pkg_id") or payload.get("mod_id") or parsed_id)
        version = self._text(payload.get("version") or parsed_version)
        if parsed_id and parsed_id != pkg_id:
            raise HTTPException(status_code=400, detail="更新包与目标 MOD 不一致")
        discovery = await self.discover(request)
        update = next(
            (row for row in discovery.data["updates_available"] if row["mod_id"] == pkg_id), None
        )
        if not update or (version and update["new_version"] != version):
            raise HTTPException(status_code=409, detail="当前账号没有该版本更新，请刷新后重试")
        if update["source"] == "private_mod_sync":
            from app.application.mod_delivery_receipt_outbox import (
                retry_delivery_receipts_best_effort,
            )
            from app.application.private_mod_delivery_artifacts import (
                update_private_mod_from_library,
            )
            from app.application.private_mod_delivery_context import (
                _private_delivery_market_token,
            )

            token = await _private_delivery_market_token(request)
            result = await update_private_mod_from_library(
                pkg_id, token, expected_version=update["new_version"], owner_scope=owner
            )
            from app.application.delivery_entitlements import refresh_delivery_entitlements

            result["entitlements_refreshed"] = await refresh_delivery_entitlements(request, token)
            result["receipts"] = await retry_delivery_receipts_best_effort(request, token)
            return ModStoreInstallResult(success=True, message=result["message"], data=result)
        from app.infrastructure.mods.install_receipts import read_verified_install

        expected_sha = update["package_sha256"]
        receipt = read_verified_install(pkg_id)
        if receipt and _verified_public_global(receipt):
            # The public market list projection may omit the digest; require the
            # exact version's published catalog receipt before retrieving bytes.
            from urllib.parse import quote

            from app.infrastructure.mods.catalog_client import catalog_get_json

            detail = await catalog_get_json(
                f"/packages/{quote(pkg_id, safe='')}/{quote(update['new_version'], safe='')}"
            )
            digest = detail.get("sha256")
            if (
                detail.get("id") != pkg_id
                or detail.get("version") != update["new_version"]
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or (expected_sha and expected_sha != digest)
            ):
                raise HTTPException(409, "无法核实公开模块更新版本及摘要")
            expected_sha = digest
        download_path = safe_catalog_download_path(
            payload.get("download_path") or payload.get("download_url") or update.get("download_url")
        )
        if download_path:
            return await self._install(
                pkg_id,
                update["new_version"],
                activate=True,
                download_path=download_path,
                expected_sha256=expected_sha,
                owner_scope=owner,
            )
        return await self._install(
            pkg_id,
            update["new_version"],
            activate=True,
            expected_sha256=expected_sha,
            owner_scope=owner,
        )

    async def discover(self, request: Request) -> ModStoreUpdatesResponse:
        from app.application.mod_update_discovery import available_updates
        from app.application.private_mod_delivery_artifacts import fetch_private_mod_library
        from app.application.private_mod_delivery_context import _private_delivery_market_token
        from app.application.tenant_workspace_prefs import resolve_workspace_owner_id
        from app.infrastructure.auth.dependencies import get_logged_in_user
        from app.infrastructure.mods.install_receipts import read_verified_install

        user = get_logged_in_user(request)
        owner = resolve_workspace_owner_id(request, user)
        installed = self._installed()
        receipts = {mid: read_verified_install(mid) for mid in installed}
        for mid in list(installed):
            receipt = receipts[mid]
            if receipt and receipt.get("owner_scope") and (receipt["owner_scope"] != owner):
                installed.pop(mid)
        public_rows = []
        private_rows = []
        errors = {}
        try:
            public_rows = [row async for row in self._packages()]
        except HTTPException:
            errors["public_catalog"] = "公共更新源暂不可用"
        token = await _private_delivery_market_token(request)
        if token:
            try:
                private_rows = await fetch_private_mod_library(token)
            except HTTPException:
                errors["private_mod_sync"] = "账号私有更新源暂不可用"
        else:
            errors["private_mod_sync"] = "未登录市场账号，未检查私有更新"
        private_installed = {
            mid
            for mid in installed
            if (receipt := receipts[mid])
            and receipt.get("owner_scope")
            and not _verified_public_global(receipt)
        }
        public_rows = [
            row
            for row in public_rows
            if str(row.get("id") or row.get("pkg_id") or "").strip() not in private_installed
        ]
        updates = available_updates(installed, public_rows, private_rows)
        return ModStoreUpdatesResponse(
            data={
                "updates_available": updates,
                "count": len(updates),
                "complete": not errors,
                "source_errors": errors,
            }
        )
