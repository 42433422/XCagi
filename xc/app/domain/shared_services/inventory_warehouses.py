"""Warehouse and storage-location inventory operations."""

from __future__ import annotations

import importlib
import logging
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger("app.domain.shared_services.inventory_service")


def _facade():
    return importlib.import_module("app.domain.shared_services.inventory_service")


class InventoryWarehouseMixin:
    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...

    @staticmethod
    def _decimal_to_float(value: Any) -> Any:
        if isinstance(value, Decimal):
            return float(value)
        return value

    @staticmethod
    def _model_to_dict(model: Any) -> dict[str, Any]:
        if model is None:
            return {}
        result = {}
        for col in model.__table__.columns:
            value = getattr(model, col.name)
            result[col.name] = InventoryWarehouseMixin._decimal_to_float(value)
        return result

    def get_warehouses(self, status: str | None = None) -> dict[str, Any]:
        return self._list_sites("Warehouse", status)

    def get_storage_locations(self, warehouse_id: int, status: str | None = None) -> dict[str, Any]:
        return self._list_sites("StorageLocation", status, warehouse_id)

    def _list_sites(
        self, kind: Literal["Warehouse", "StorageLocation"], status: str | None,
        warehouse_id: int | None = None,
    ) -> dict[str, Any]:
        with _facade().get_db() as db:
            model = getattr(_facade(), kind)
            query = db.query(model)
            if kind == "StorageLocation":
                query = query.filter(model.warehouse_id == warehouse_id)
            if status:
                query = query.filter(model.status == status)
            rows = query.order_by(model.code).all()
            return {
                "success": True,
                "data": [self._model_to_dict(row) for row in rows],
                "count": len(rows),
            }

    def get_warehouse(self, warehouse_id: int) -> dict[str, Any]:
        with _facade().get_db() as db:
            warehouse = (
                db.query(_facade().Warehouse).filter(_facade().Warehouse.id == warehouse_id).first()
            )
            if not warehouse:
                return {"success": False, "message": "仓库不存在"}
            return {"success": True, "data": self._model_to_dict(warehouse)}

    def create_warehouse(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._create_site(data, location=False)

    def create_storage_location(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._create_site(data, location=True)

    def _create_site(self, data: dict[str, Any], *, location: bool) -> dict[str, Any]:
        with _facade().get_db() as db:
            try:
                if location:
                    model = _facade().StorageLocation
                    fields = {
                        "warehouse_id": data.get("warehouse_id"),
                        "max_capacity": self._decimal_to_float(data.get("max_capacity")),
                        "current_capacity": self._decimal_to_float(data.get("current_capacity", 0)),
                    }
                else:
                    model = _facade().Warehouse
                    fields = {key: data.get(key) for key in ("type", "address", "manager")}
                row = model(
                    code=data.get("code"),
                    name=data.get("name"),
                    status=data.get("status", "active"),
                    created_at=datetime.now(),
                    **fields,
                )
                db.add(row)
                return self._commit_site(db, row)
            except RECOVERABLE_ERRORS as exc:
                db.rollback()
                _facade().logger.error("创建库位失败: %s" if location else "创建仓库失败: %s", exc)
                return {"success": False, "message": str(exc)}

    def _commit_site(self, db: Any, row: Any) -> dict[str, Any]:
        db.commit()
        db.refresh(row)
        return {"success": True, "data": self._model_to_dict(row)}

    def update_warehouse(self, warehouse_id: int, data: dict[str, Any]) -> dict[str, Any]:
        return self._change_site(warehouse_id, data, action="更新仓库")

    def delete_warehouse(self, warehouse_id: int) -> dict[str, Any]:
        return self._change_site(warehouse_id, {}, action="删除仓库")

    def update_storage_location(self, location_id: int, data: dict[str, Any]) -> dict[str, Any]:
        return self._change_site(location_id, data, action="更新库位")

    def _change_site(
        self, site_id: int, data: dict[str, Any], *, action: Literal["更新仓库", "删除仓库", "更新库位"]
    ) -> dict[str, Any]:
        with _facade().get_db() as db:
            try:
                location = action == "更新库位"
                model = _facade().StorageLocation if location else _facade().Warehouse
                row = db.query(model).filter(model.id == site_id).first()
                if not row:
                    return {"success": False, "message": "库位不存在" if location else "仓库不存在"}
                if action == "删除仓库":
                    row.status = "deleted"
                    db.commit()
                    return {"success": True, "message": "仓库已删除"}
                if location:
                    for field in ("code", "name", "max_capacity", "status"):
                        if field in data:
                            value = data[field]
                            if field == "max_capacity":
                                value = self._decimal_to_float(value)
                            setattr(row, field, value)
                else:
                    for key, value in data.items():
                        if hasattr(row, key):
                            setattr(row, key, value)
                    row.updated_at = datetime.now()
                return self._commit_site(db, row)
            except RECOVERABLE_ERRORS as exc:
                db.rollback()
                _facade().logger.error(f"{action}失败: %s", exc)
                return {"success": False, "message": str(exc)}
