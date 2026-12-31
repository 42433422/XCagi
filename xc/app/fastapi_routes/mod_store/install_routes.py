"""Local upload and catalog or customer-seed installation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile

from app.application.mod_store.schemas import ModStoreInstallResult

from .commands import LocalCommands
from .packages import PackageInstaller


class InstallRoutes:
    """Local upload and catalog or customer-seed installation."""

    def __init__(
        self,
        *,
        packages: Callable[[], PackageInstaller],
        commands: Callable[[], LocalCommands],
    ) -> None:
        router = self.router = APIRouter()

        @router.post("/upload", response_model=ModStoreInstallResult)
        async def mod_store_upload(
            request: Request,
            file: UploadFile = File(..., description="Mod 包文件 (.xcmod、.xcemp 或 .zip)"),
            activate: Annotated[bool | None, Query(description="安装后是否立即激活")] = None,
            form_activate: Annotated[bool | None, Form(alias="activate")] = None,
        ) -> ModStoreInstallResult:
            """上传 Mod 包到本机并自动安装。

            进化状态闭环（2026-07-20）：
              - 接受 multipart/form-data 文件上传（最大 100MB）
              - 校验文件扩展名（.xcmod / .xcemp / .zip）
              - 落地到临时文件后调用 ``mod_manager.install_mod_package``
              - 返回安装结果（含 manifest 元数据）
            """
            from .requests import request_owner_scope

            def resolve_owner_scope() -> str:
                return request_owner_scope(request)

            try:
                owner_scope = resolve_owner_scope()
                if (
                    activate is not None
                    and form_activate is not None
                    and activate != form_activate
                ):
                    raise HTTPException(status_code=422, detail="activate 参数冲突")
            except HTTPException:
                await file.close()
                raise
            resolved_activate = activate if activate is not None else form_activate
            from app.application.mod_delivery_receipt_outbox import employee_receipt_identity, record_employee_upload

            identity = employee_receipt_identity(request)
            def observe(archive: Path, succeeded: bool) -> None:
                if identity and employee_receipt_identity(request) == identity:
                    record_employee_upload(identity, archive, succeeded)

            result = await packages().upload(
                file,
                True if resolved_activate is None else resolved_activate,
                owner_scope=owner_scope,
                owner_scope_check=resolve_owner_scope,
                **({"employee_observe": observe} if identity else {}),
            )
            if identity:
                # The original login/refresh retry also handles offline queued events.
                from app.application.private_mod_delivery_context import _private_delivery_market_token
                from app.application.mod_delivery_receipt_outbox import retry_delivery_receipts_best_effort

                try:
                    async with asyncio.timeout(3):
                        token = await _private_delivery_market_token(request)
                        if token and employee_receipt_identity(request) == identity:
                            await retry_delivery_receipts_best_effort(request, token)
                except Exception:  # Independent receipt network path must never undo an install result.
                    import logging

                    logging.getLogger(__name__).warning("Employee receipt synchronization deferred", exc_info=True)
            return result

        self.mod_store_upload = mod_store_upload

        @router.post("/install", response_model=ModStoreInstallResult)
        async def mod_store_install(request: Request) -> ModStoreInstallResult:
            return await commands().install(request)

        self.mod_store_install = mod_store_install

        @router.post("/install-industry-seed", response_model=ModStoreInstallResult)
        async def mod_store_install_industry_seed(request: Request) -> ModStoreInstallResult:
            """L2：从 industry-seeds 池安装所选行业中性 Mod；池缺失时 Catalog 兜底。"""
            return await commands().install_industry_seed(request)

        self.mod_store_install_industry_seed = mod_store_install_industry_seed

        @router.post("/install-customer-delivery-seed", response_model=ModStoreInstallResult)
        async def mod_store_install_customer_delivery_seed(
            request: Request,
        ) -> ModStoreInstallResult:
            """账号定制交付：从服务器下载客户种子包并导入本地业务数据。"""
            return await commands().install_customer_delivery_seed(request)

        self.mod_store_install_customer_delivery_seed = mod_store_install_customer_delivery_seed
