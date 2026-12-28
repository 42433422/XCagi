"""The installed customer Mod has a single owner-bound read operation."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.mod_sdk.ai_quota_manager import customer_resource_request


def register_fastapi_routes(app, mod_id):
    router = APIRouter(prefix=f"/api/mod/{mod_id}")

    @router.get("/status")
    async def status(request: Request):
        return JSONResponse(
            await customer_resource_request(request), headers={"Cache-Control": "no-store"},
        )

    app.include_router(router)


def mod_init():
    pass
