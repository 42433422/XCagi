"""Response builders for AI-assistant compatibility routes."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from app.fastapi_routes._route_helpers import route_failure, route_success


def ok(data: Any = None, **extra: Any) -> dict[str, Any]:
    return route_success(**extra) if data is None else route_success(data=data, **extra)


def fail(message: str, status: int = 400, **extra: Any) -> JSONResponse:
    return route_failure(status, message=message, **extra)


def shipment_failure(result: dict[str, Any]) -> tuple[dict[str, Any], int]:
    from app.domain.shipment.shipment_quantities import shipment_quantity_hint

    code = str(result.get("error_code") or "")[:64]
    hint = shipment_quantity_hint(code)
    return {"success": False, "message": hint or "生成失败", "error_code": code or None}, (
        400 if hint else 500
    )
