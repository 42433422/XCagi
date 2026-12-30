"""ERP 域工作流路由：客户/产品/物料/库存/采购/销售/报表/资金。"""

from __future__ import annotations

import logging
from typing import TypedDict

logger = logging.getLogger(__name__)
from app.domain.shared_services.tools_workflow_business_db import supported_read_fields
from app.domain.shared_services.tools_workflow_common import (
    _business_db_target_candidates,
)

# Module-load-time default so a globals patch cannot skew facade-override detection.
_DEFAULT_TARGET_CANDIDATES = _business_db_target_candidates


def _resolve_target_candidates():
    """目标解析晚绑定：facade 属性 patch 与本模块全局 patch 两个接缝等价生效。"""
    from app.services import tools_workflow_registered as facade

    resolved = getattr(facade, "_business_db_target_candidates", None)
    if resolved is not None and resolved is not _DEFAULT_TARGET_CANDIDATES:
        return resolved
    return _business_db_target_candidates


def _registered_router_customers(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action == "import":
        from io import BytesIO

        from app.application import get_customer_app_service
        from app.utils.path_io.upload_helpers import read_capability_upload

        content = read_capability_upload(
            params,
            runtime_context,
            namespace="customer-import",
            suffixes=frozenset({".xlsx", ".xlsm"}),
        )
        return dict(get_customer_app_service().import_from_excel(BytesIO(content)) or {})
    from app.application import get_customer_app_service

    svc = get_customer_app_service()
    unit_name = str(
        params.get("unit_name") or params.get("customer_name") or params.get("name") or ""
    ).strip()
    if action in {"create", "ensure_exists", "upsert"}:
        from app.domain.shared_services.business_db_customer_mutations import (
            execute_customer_create_like,
        )

        return execute_customer_create_like(
            action, params, svc=svc, resolve_targets=_resolve_target_candidates()
        )
    if action == "export":
        keyword = str(params.get("keyword") or unit_name or "").strip() or None
        return dict(
            svc.export_to_excel(
                keyword=keyword,
                template_id=params.get("template_id"),
                **({"runtime_context": runtime_context} if runtime_context.get("run_id") else {}),
            )
            or {}
        )
    if action == "query":
        if not supported_read_fields("customers", "customers", params):
            return {"success": False, "error_code": "invalid_customer_selector", "data": []}
        if "customer_names" in params:
            return svc.query_exact_names(params)
        if "id" in params or "customer_id" in params:
            raw_id = params.get("id") if params.get("id") is not None else params.get("customer_id")
            text_id = str(raw_id).strip()
            if not text_id.isdecimal() or int(text_id) <= 0:
                return {"success": False, "message": "客户 id 须为正整数", "error_code": "invalid_id"}
            result = svc.get_by_id(int(text_id))
            fields = {"data": result.get("data")}
        else:
            keyword = str(params.get("keyword") or unit_name or "").strip()
            result = svc.get_all(keyword=keyword, page=1, per_page=20)
            fields = {"data": result.get("data", []), "total": result.get("total")}
        return {"success": bool(result.get("success")), **fields, "raw": result}
    if action in ("update", "delete"):
        customer_id = int(params.get("id") or params.get("customer_id") or 0)
        if customer_id <= 0:
            return {"success": False, "message": "缺少 id"}
        if action == "delete":
            result = svc.delete(customer_id, force=bool(params.get("force")), runtime_context=runtime_context)
            return dict(result or {})
        payload = {
            key: params[key]
            for key in ("contact_person", "contact_phone", "contact_address")
            if key in params and params[key] is not None
        }
        if unit_name:
            payload["customer_name"] = unit_name
        if "contact_address" not in payload and params.get("address") is not None:
            payload["contact_address"] = params["address"]
        if "expected_version" in params:
            payload["expected_version"] = params.get("expected_version")
        update_result = svc.update(customer_id, payload)
        if update_result.get("success"):
            return {"success": True, "data": update_result.get("data", {})}
        rejected = {"success": False, "message": update_result.get("message") or "更新失败"}
        if update_result.get("error_code"):
            rejected["error_code"] = update_result.get("error_code")
        return rejected
    if action == "batch_delete":
        raw_ids = params.get("ids") or params.get("customer_ids") or []
        if not isinstance(raw_ids, list) or not raw_ids:
            return {"success": False, "message": "ids 须为非空数组"}
        result = svc.batch_delete(raw_ids, force=bool(params.get("force")), runtime_context=runtime_context)
        return dict(result or {})
    if action == "clear":
        collected: list[int] = []
        page = 1
        while True:
            listed = svc.get_all(keyword=None, page=page, per_page=100)
            if not isinstance(listed, dict) or listed.get("success") is not True:
                return {
                    **(listed if isinstance(listed, dict) else {}),
                    "success": False,
                    "message": (listed.get("message") if isinstance(listed, dict) else None)
                    or "读取客户列表失败，未执行清理",
                }
            rows = listed.get("data")
            if not isinstance(rows, list):
                return {"success": False, "message": "客户列表响应无效，未执行清理"}
            if not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    collected.append(int(row.get("id") or row.get("customer_id") or 0))
                except (TypeError, ValueError):
                    continue
            total = listed.get("total")
            if isinstance(total, int) and len(collected) >= total:
                break
            if len(rows) < 100:
                break
            page += 1
        collected = [item for item in collected if item > 0]
        if not collected:
            return {"success": True, "message": "客户列表为空，无需清理", "deleted_count": 0}
        result = dict(
            svc.batch_delete(collected, force=True, runtime_context=runtime_context) or {}
        )
        result.setdefault("deleted_count", len(collected))
        return result
    if action == "add_address":
        payload = dict(params or {})
        return dict(svc.add_address(payload) or {})
    if action in ("set_credit_limit", "get_addresses"):
        customer_id = int(params.get("customer_id") or params.get("id") or 0)
        if customer_id <= 0:
            return {"success": False, "message": "缺少 customer_id"}
        if action == "get_addresses":
            return dict(svc.get_addresses(customer_id) or {})
        limit = params.get("credit_limit") or params.get("limit") or 0
        return dict(svc.set_credit_limit(customer_id, limit) or {})
    return {"success": False, "message": f"未注册的 customers 动作: {action}"}


class _Page(TypedDict):
    page: int
    per_page: int


def _page(params: dict) -> _Page:
    return {"page": int(params.get("page") or 1), "per_page": int(params.get("per_page") or 20)}


def _update_args(params: dict, key: str) -> tuple[int, dict]:
    return int(params.get(key) or 0), {k: v for k, v in params.items() if k != key}


def _registered_router_inventory(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action == "setup_warehouse":
        from app.application.inventory_default_warehouse import ensure_default_warehouse
        from app.db.session import get_db

        tenant_id = runtime_context.get("tenant_id")
        if not tenant_id:
            return {
                "success": False,
                "error_code": "tool_permission_denied",
                "http_status_code": 403,
            }
        with get_db() as db:
            warehouse, created = ensure_default_warehouse(db, int(tenant_id))
            data = {
                "id": warehouse.id,
                "code": warehouse.code,
                "name": warehouse.name,
                "status": warehouse.status,
                "created": bool(created),
            }
        return {
            "success": True,
            "data": data,
            "message": (
                "已创建默认仓库，请先入库再销售发货" if created else "已有可用仓库，无需初始化"
            ),
        }
    from app.application.inventory_app_service import InventoryAppService

    svc = InventoryAppService()

    if action == "create_storage_location":
        return svc.create_storage_location(dict(params or {}))
    if action == "update_storage_location":
        return svc.update_storage_location(*_update_args(params, "location_id"))
    if action == "create_warehouse":
        return svc.create_warehouse(dict(params or {}))
    if action == "update_warehouse":
        return svc.update_warehouse(*_update_args(params, "warehouse_id"))
    if action == "delete_warehouse":
        return svc.delete_warehouse(int(params.get("warehouse_id") or 0))
    if action in ("stock_in", "stock_out", "transfer"):
        movement = {key: params.get(key) for key in ("product_id", "batch_no", "operator", "remark")}
        if action == "transfer":
            return svc.inventory_transfer(
                **movement,
                execution_key=runtime_context.get("idempotency_key"),
                from_warehouse_id=params.get("from_warehouse_id"),
                to_warehouse_id=params.get("to_warehouse_id"),
                quantity=float(params.get("quantity", 0)),
                from_location_id=params.get("from_location_id"),
                to_location_id=params.get("to_location_id"),
            )
        for field in ("warehouse_id", "location_id", "reference_type", "reference_id"):
            movement[field] = params.get(field)
        if action == "stock_out":
            return svc.inventory_out(**movement, quantity=float(params.get("quantity", 0)))
        for optional in ("model_number", "warehouse_name"):
            if optional in params:
                movement[optional] = params[optional]
        price = params.get("unit_price")
        return svc.inventory_in(
            **movement,
            quantity=params.get("quantity"),
            unit_price=None if price is None else float(str(price)),
        )
    if action == "low_stock_alert":
        from app.application.material_app_service import get_material_app_service

        threshold = params.get("threshold")
        return get_material_app_service().get_low_stock_materials(
            float(threshold) if threshold is not None else None
        )
    if action == "replenishment_suggest":
        from app.domain.shared_services.replenishment_service import suggest_replenishment

        if "source_event_log_id" in params:
            return svc.review_committed_replenishment(params, runtime_context)
        return suggest_replenishment(
            threshold=params.get("threshold"), per_page=int(params.get("per_page") or 50)
        )
    if action == "inventory_count":
        from app.domain.shared_services.inventory_service import InventoryService

        inv_svc = InventoryService()
        return inv_svc.inventory_count(
            product_id=int(params.get("product_id") or 0),
            warehouse_id=int(params.get("warehouse_id") or 0),
            actual_quantity=params.get("actual_quantity", 0),
            **({"ledger_id": params["ledger_id"]} if "ledger_id" in params else {}),
            batch_no=params.get("batch_no"),
            location_id=params.get("location_id"),
            operator=params.get("operator"),
            remark=params.get("remark"),
            confirmed=params.get("confirmed", False),
            expected_book_quantity=params.get("expected_book_quantity"),
            expected_baseline_version=params.get("expected_baseline_version"),
        )
    if action == "query_transactions":
        from app.domain.shared_services.inventory_service import InventoryService

        inv_svc = InventoryService()
        return inv_svc.query_transactions(
            product_id=params.get("product_id"),
            warehouse_id=params.get("warehouse_id"),
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            **_page(params),
        )
    return {"success": False, "message": f"未注册的 inventory 动作: {action}"}


def _registered_router_purchase(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.application.facades.inventory_facade import PurchaseService

    if action in {"create_order", "create_inbound"} and runtime_context.get("run_id"):
        from app.domain.shared_services.purchase_service import purchase_execution_number

        number = purchase_execution_number(
            action,
            str(runtime_context["run_id"]),
            str(runtime_context.get("step_id") or ""),
            str(runtime_context.get("tenant_id") or ""),
        )
        if action == "create_inbound" and not params.get("order_id"):
            return {"success": False, "message": "自治采购入库需要原已审批订单"}
        params = {**params, "inbound_no" if action == "create_inbound" else "order_no": number}

    svc = PurchaseService()
    if action in ("list_suppliers", "get_suppliers", "query_suppliers"):
        return svc.get_suppliers(
            status=params.get("status"),
            keyword=str(params.get("keyword") or params.get("search") or "").strip() or None,
        )
    if action in ("list_orders", "get_orders", "list_purchase_orders", "query_orders"):
        return svc.get_purchase_orders(
            supplier_id=params.get("supplier_id"), status=params.get("status"), **_page(params)
        )
    if action in ("list_inbounds", "get_inbounds", "list_purchase_inbounds", "query_inbounds"):
        return svc.get_purchase_inbounds(
            supplier_id=params.get("supplier_id"), order_id=params.get("order_id"), **_page(params)
        )
    if action == "create_supplier":
        return svc.create_supplier(dict(params or {}))
    if action == "update_supplier":
        return svc.update_supplier(*_update_args(params, "supplier_id"))
    if action == "delete_supplier":
        return svc.delete_supplier(int(params.get("supplier_id") or 0))
    if action == "create_order":
        return svc.create_purchase_order(dict(params or {}))
    if action == "update_order":
        return svc.update_purchase_order(*_update_args(params, "order_id"))
    if action == "approve_order":
        approval = runtime_context.get("_tool_approval_scope")
        if (
            not isinstance(approval, dict)
            or (approval.get("tool_id"), approval.get("action")) != ("purchase", "approve_order")
            or not isinstance(approval.get("approved_by"), str)
            or not approval["approved_by"].strip()
        ):
            return {"success": False, "message": "采购审批缺少原操作的人审回执"}
        return svc.approve_purchase_order(int(params.get("order_id") or 0), approval["approved_by"])
    if action == "cancel_order":
        return svc.cancel_purchase_order(int(params.get("order_id") or 0))
    if action == "create_inbound":
        return svc.create_purchase_inbound(dict(params or {}))
    if action == "post_return":
        # Use the same ToolSpecV2/approval/tenant execution path. The posting
        # service independently checks the original approval and frozen inputs.
        return svc.post_purchase_return(dict(params or {}))
    return {"success": False, "message": f"未注册的 purchase 动作: {action}"}


def _registered_router_sales(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.application.sales_app_service import SalesAppService

    svc = SalesAppService()
    if action == "create_order":
        from app.application.sales_order_creation import create_confirmed_order

        return create_confirmed_order(dict(params or {}))
    if action in ("query", "list", "get_orders"):
        return svc.query(
            status=params.get("status"),
            customer_id=params.get("customer_id"),
            customer_name=params.get("customer_name"),
            keyword=str(params.get("keyword") or params.get("search") or "").strip() or None,
            **_page(params),
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            payment_state=params.get("payment_state"),
            min_amount_exclusive=params.get("min_amount_exclusive"),
            region=params.get("region"),
        )
    if action == "quote":
        return svc.quote(dict(params or {}))
    if action == "confirm":
        return svc.confirm(int(params.get("order_id") or 0))
    if action == "deliver":
        return svc.deliver(
            int(params.get("order_id") or 0),
            int(params.get("item_id") or 0),
            float(params.get("quantity") or 0.0),
            warehouse_id=int(params.get("warehouse_id") or 0),
            idempotency_key=params.get("idempotency_key"),
        )
    if action == "invoice":
        return svc.invoice(int(params.get("order_id") or 0))
    if action == "credit_note":
        return svc.credit_note(int(params.get("order_id") or 0))
    if action == "payment":
        return svc.payment(
            int(params.get("order_id") or 0),
            params.get("amount"),
            idempotency_key=params.get("idempotency_key"),
        )
    if action == "refund":
        return svc.refund(int(params.get("allocation_id") or 0))
    if action == "cancel":
        return svc.cancel(int(params.get("order_id") or 0))
    if action == "execute_closed_loop":
        return svc.execute_closed_loop(dict(params["payload"]))
    if action == "verify_closed_loop":
        from app.application.sales.verification import verify_closed_loop

        return verify_closed_loop(dict(params.get("payload") or {}))
    return {"success": False, "message": f"未注册的 sales 动作: {action}"}


def _registered_router_reports(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.domain.shared_services.report_service import (
        REPORT_FILTERS,
        ReportService,
        report_source_ambiguous,
        resolve_report_type,
    )

    svc = ReportService()
    if action.endswith("_summary") and action.removesuffix("_summary") in REPORT_FILTERS:
        return svc.query_report(action.removesuffix("_summary"), params)
    if action == "dashboard":
        return svc.get_dashboard_summary()
    if action != "export":
        return {"success": False, "message": f"未注册的 reports 动作: {action}"}
    if report_source_ambiguous(params):
        return {
            "success": False,
            "message": "显式表格数据不能同时指定数据库报表查询条件",
            "error_code": "report_source_ambiguous",
        }
    report_type = resolve_report_type(params, user_message)
    rows = params.get("data")
    if rows is None:
        if report_type not in REPORT_FILTERS:
            return {
                "success": False,
                "message": "请指定销售、库存或采购报表类型",
                "error_code": "missing_report_type",
            }
        report = svc.query_report(report_type, params)
        if not report.get("success"):
            return report
        rows = report.get("data") or []
    exported = svc.export_to_excel(
        report_type=report_type, data=rows, filename=str(params.get("filename") or report_type)
    )
    run_id = str(runtime_context.get("run_id") or "")
    if not run_id or not exported.get("success"):
        return exported
    from app.application.agent_orchestrator.artifact_files import store_scoped_run_file

    artifact = store_scoped_run_file(
        exported["data"], name=exported["filename"], context=runtime_context
    )
    from app.application.agent_orchestrator.artifact_files import verified_spreadsheet_path

    return {
        "success": True,
        "message": "报表文件已生成",
        "row_count": len(rows),
        "data": {"file_path": str(verified_spreadsheet_path(run_id, artifact))},
        "artifacts": [artifact],
    }


def _registered_router_finance(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.application.finance_app_service import FinanceAppService

    svc = FinanceAppService()
    if action in ("list_transactions", "list", "query", "get_transactions"):
        return svc.list_transactions(
            transaction_type=params.get("transaction_type"),
            status=params.get("status"),
            **_page(params),
        )
    if action == "create_transaction":
        payload = dict(params or {})
        reference_id = payload.get("reference_id")
        if isinstance(reference_id, int) and not isinstance(reference_id, bool):
            payload["reference_id"] = str(reference_id)
        return svc.create_transaction(payload)
    if action == "update_transaction":
        return svc.update_transaction(*_update_args(params, "transaction_id"))
    if action == "delete_transaction":
        return svc.delete_transaction(int(params.get("transaction_id") or 0))
    if action in ("ledger_query", "query_ledger"):
        from app.domain.shared_services.accounting_services import query_financial_ledger

        return query_financial_ledger(**dict(params or {}))
    if action == "journal_entry_create":
        from app.domain.shared_services.accounting_services import create_journal_entry

        return create_journal_entry(dict(params or {}))
    if action == "journal_entry_reverse":
        from app.domain.shared_services.accounting_services import journal_entry_reverse

        entry_id = int(params.get("entry_id") or params.get("id") or 0)
        if entry_id <= 0:
            return {"success": False, "message": "缺少 entry_id"}
        return journal_entry_reverse(entry_id, description=params.get("description"))
    if action == "aging_report":
        from app.domain.shared_services.accounting_services import aging_report

        raw_type = str(params.get("account_type") or params.get("party_type") or "应收").strip()
        if raw_type in ("应收", "receivable", "客户"):
            party_type = "receivable"
        elif raw_type in ("应付", "payable", "供应商"):
            party_type = "payable"
        else:
            party_type = raw_type
        party_id = int(params.get("party_id") or params.get("customer_id") or 0)
        return aging_report(party_type=party_type, party_id=party_id)
    if action == "chart_seed":
        from app.domain.shared_services.accounting_services import seed_default_chart_of_accounts

        return seed_default_chart_of_accounts()
    return {"success": False, "message": f"未注册的 finance 动作: {action}"}
