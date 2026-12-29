from __future__ import annotations

from time import perf_counter
from unittest.mock import patch

import pytest
from xcagi_core import string_constraint_error as _string_constraint_error

from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import (
    _default_fixture,
    build_tool_specs_v2,
    get_tool_action_spec,
    validate_tool_call,
    validate_tool_result,
    validate_tool_spec_fixtures,
)
from app.db.models.permission import DEFAULT_PERMISSIONS
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.mark.parametrize("customer", [{"customer_id": 1}, {"customer_name": "客户甲"}])
def test_quote_contract_accepts_name_or_id_and_rejects_missing_price(customer):
    from app.application.tools.registered_capabilities import resolve_registered_capability_call

    params = {**customer, "items": [{"model_number": "A100", "quantity": 2, "unit_price": 50}]}
    assert validate_tool_call("sales", "quote", params).ok
    assert resolve_registered_capability_call(
        {"tool_id": "sales", "action": "quote", "params": params}
    )["success"]
    del params["items"][0]["unit_price"]
    assert not validate_tool_call("sales", "quote", params).ok
    assert not resolve_registered_capability_call(
        {"tool_id": "sales", "action": "quote", "params": params}
    )["success"]


def test_quote_requires_customer_even_when_details_are_complete():
    params = {"items": [{"model_number": "A100", "quantity": 2, "unit_price": 50}]}
    assert not validate_tool_call("sales", "quote", params).ok


@pytest.mark.parametrize("action,key", [("preview", "file_paths"), ("execute", "run_ids")])
def test_etl_batch_arrays_reject_overflow_without_silently_dropping_work(action, key):
    from copy import deepcopy

    params = {key: [f"f{i}.xlsx" for i in range(60)]}
    if action == "execute":
        params["preview_revisions"] = dict.fromkeys(params[key], "a" * 64)
    original = deepcopy(params)
    for options in ({}, {"allow_references_from": set()}):
        validation = validate_tool_call("elt_import", action, params, **options)
        assert not validation.ok and validation.error_code == "schema_validation_failed"
        assert "数量超限" in validation.message
        assert params == original


@pytest.mark.parametrize(
    "params, accepted",
    [
        ({"model_number": "A100", "warehouse_name": "主仓库", "quantity": 50}, True),
        ({"product_id": 1, "warehouse_id": 2, "quantity": 50}, True),
        ({"model_number": "A100", "quantity": 50}, False),
        ({"model_number": "A100", "warehouse_name": "主仓库", "quantity": -50}, False),
    ],
)
def test_stock_in_contract_requires_destination_and_valid_quantity(params, accepted):
    from app.application.tools.registered_capabilities import resolve_registered_capability_call

    assert validate_tool_call("inventory", "stock_in", params).ok is accepted
    assert (
        resolve_registered_capability_call(
            {"tool_id": "inventory", "action": "stock_in", "params": params}
        )["success"]
        is accepted
    )


@pytest.mark.parametrize(
    "action, read_only, permission",
    [
        ("query", True, "dataset.read"),
        ("ingest_document", False, "dataset.write"),
        ("clear_dataset", False, "dataset.write"),
        ("delete_document", False, "dataset.write"),
        ("rollback_version", False, "dataset.write"),
        ("update_document_acl", False, "dataset.write"),
        ("rebuild_index", False, "dataset.write"),
    ],
)
def test_dataset_query_read_only_contract_comes_from_authoritative_registry(
    action, read_only, permission
):
    from app.services.tools_execution.registry import get_workflow_tool_registry

    metadata = get_workflow_tool_registry()["dataset_rag"]["actions"][action]
    spec = get_tool_action_spec("dataset_rag", action)
    assert spec is not None
    assert (metadata.get("read_only") is True) is read_only
    assert spec.read_only is read_only
    assert spec.permission == permission
    assert spec.risk == metadata["risk"]
    assert spec.idempotent is metadata["idempotent"]


def test_inventory_transaction_query_reads_empty_sql_without_claiming_a_write(
    trusted_actor, monkeypatch
):
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from app.application.agent_orchestrator.business_action_ledger import BusinessActionLedger

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["tool.inventory.query_transactions"])
    denied = trusted_actor(role="no-inventory", permissions=[])

    def dump():
        with actor.factory.kw["bind"].connect() as db:
            return list(db.connection.driver_connection.iterdump())

    def reject_claim(*args, **kwargs):
        pytest.fail("A reviewed inventory query must not claim a business write")

    def read_sql_only(connection, cursor, statement, parameters, context, executemany):
        assert statement.lstrip().split()[0].upper() in {"SELECT", "PRAGMA"}, statement

    def query(context, **params):
        return AgentToolExecutor().execute(
            AgentStep(
                node_id="inventory-query",
                tool_id="inventory",
                action="query_transactions",
                params=params,
            ),
            runtime_context=context,
        )

    monkeypatch.setattr(BusinessActionLedger, "claim", reject_claim)
    before = dump()
    event.listen(Engine, "before_cursor_execute", read_sql_only)
    try:
        for _ in range(2):
            assert query(actor.context) == {
                "success": True,
                "data": [],
                "total": 0,
                "page": 1,
                "per_page": 20,
            }
        assert query(denied.context)["error_code"] == "tool_permission_denied"
        assert query({})["error_code"] == "tool_identity_required"
        assert query(actor.context, tenant_id=8)["error_code"] == "tool_identity_override"
    finally:
        event.remove(Engine, "before_cursor_execute", read_sql_only)
    assert dump() == before


def _contract(specs, tool, action, *, required=None, inputs=None, outputs=None, **attributes):
    """Check the advertised schema and registered metadata against independent expectations."""
    spec = specs[tool, action]
    for key, expected in attributes.items():
        actual = getattr(spec, key)
        if isinstance(expected, bool):
            assert actual is expected, (tool, action, key)
        else:
            assert actual == expected, (tool, action, key)
    if required is not None:
        assert spec.required_params == spec.input_schema["required"] == required
    if inputs is not None:
        assert spec.input_schema["required"] == inputs
    if outputs is not None:
        assert spec.output_schema["required"] == outputs
    return spec


def test_build_tool_specs_v2_exposes_business_db_and_employee_contracts() -> None:
    specs = build_tool_specs_v2()

    # Only actions whose implementation cannot publish or persist output may
    # use the explicit read-only result contract. Analyzer accepts output_json;
    # OCR request publishes an event, so neither inherits its read siblings.
    for tool, actions in {
        "materials": ("list", "query"),
        "template_extract": ("extract", "view"),
        "excel_toolkit": ("view", "merged", "styles", "structure"),
        "ocr": ("recognize", "extract", "analyze", "recognize_and_extract"),
    }.items():
        assert all(specs[(tool, action)].read_only for action in actions)
    for tool, action in (
        ("ocr", "request"),
        ("excel_analyzer", "analyze"),
        ("materials", "create"),
        ("document_template", "create"),
        ("generate_office_document", "execute"),
    ):
        assert specs[(tool, action)].read_only is False

    _contract(
        specs, "business_db", "read", risk="low", read_only=True, idempotent=True, permission="business_db.read", required=["entity"],
    )
    write_spec = _contract(specs, "business_db", "write", risk="medium", read_only=False, idempotent=False)
    assert write_spec.input_schema["properties"]["payload"]["type"] == "object"
    employee_spec = _contract(
        specs, "employee", "execute", risk="medium", timeout_seconds=600, outputs=["success", "message", "data"],
    )
    assert employee_spec.permission == "employee.execute" and not employee_spec.idempotent
    assert "task" in employee_spec.required_params
    assert employee_spec.test_fixtures[0]["input"]["task"] == "Prepare a quote"
    customer_update_spec = _contract(specs, "customers", "update", risk="medium", required=["id"])
    assert customer_update_spec.test_fixtures[0]["input"]["id"] == 7
    _contract(specs, "customers", "delete", risk="high", permission="customer.edit")
    customer_batch_spec = _contract(specs, "customers", "batch_delete", risk="high", inputs=["ids"])
    assert customer_batch_spec.test_fixtures[0]["output"]["deleted"] == 2
    product_update_spec = _contract(specs, "products", "update", risk="medium", required=["id"])
    assert product_update_spec.test_fixtures[0]["input"]["id"] == 7
    _contract(specs, "products", "delete", risk="high", permission="product.edit")
    product_batch_spec = _contract(specs, "products", "batch_create", risk="high", inputs=["products"])
    assert product_batch_spec.test_fixtures[0]["output"]["data"]["success_count"] == 1
    _contract(
        specs, "business_event", "print_label", risk="high", idempotent=False, required_params=["document_name"], outputs=["success", "job_id", "event"],
    )
    inventory_event_spec = _contract(
        specs, "business_event", "inventory_update", risk="high", inputs=["product_id"],
    )
    assert inventory_event_spec.test_fixtures[0]["output"]["event"] == "inventory.changed"
    inventory_query_spec = _contract(
        specs, "inventory", "query_transactions", risk="low", permission="tool.inventory.query_transactions",
    )
    assert inventory_query_spec.read_only and inventory_query_spec.idempotent
    for action in ("stock_in", "stock_out", "inventory_count"):
        assert not specs[("inventory", action)].is_read_only_call({})

    stock_in_spec = _contract(specs, "inventory", "stock_in", risk="high", inputs=["quantity"])
    assert stock_in_spec.test_fixtures[0]["output"]["data"]["transaction_type"] == "in"
    _contract(
        specs, "inventory", "delete_warehouse", risk="high", permission="tool.inventory.delete_warehouse",
    )
    purchase_approve_spec = _contract(
        specs, "purchase", "approve_order", risk="high", required_params=["order_id"], permission="tool.purchase.approve_order",
    )
    assert purchase_approve_spec.test_fixtures[0]["input"]["approver"] == "manager"
    purchase_inbound_spec = _contract(specs, "purchase", "create_inbound", risk="high")
    assert purchase_inbound_spec.input_schema["properties"]["items"]["type"] == "array"
    assert purchase_inbound_spec.test_fixtures[0]["output"]["data"]["order_id"] == 9
    finance_create_spec = _contract(
        specs, "finance", "create_transaction", risk="high", required=["transaction_type", "amount"],
    )
    assert finance_create_spec.test_fixtures[0]["input"]["transaction_type"] == "expense"
    finance_delete_spec = _contract(
        specs, "finance", "delete_transaction", risk="high", permission="tool.finance.delete_transaction",
    )
    assert finance_delete_spec.test_fixtures[0]["input"]["transaction_id"] == 31
    shipment_create_spec = _contract(
        specs, "shipment_records", "create", risk="high", required_params=["unit_name"],
    )
    assert len(shipment_create_spec.input_schema["allOf"]) == 2
    assert shipment_create_spec.test_fixtures[0]["output"]["data"]["id"] == 7
    _contract(
        specs, "shipment_records", "update", risk="medium", permission="shipment.edit", receipt_permission="tool.shipment_records.update",
    )
    shipment_delete_spec = _contract(specs, "shipment_records", "delete", risk="high")
    assert shipment_delete_spec.test_fixtures[0]["output"]["deleted_count"] == 1
    shipment_order_generate_spec = _contract(
        specs, "shipment_orders", "generate", risk="high", permission="shipment.create", required=["unit_name", "products"],
    )
    assert shipment_order_generate_spec.test_fixtures[0]["output"]["record_id"] == 7
    _contract(
        specs, "shipment_orders", "generate_batch", risk="high", inputs=["shipments"], outputs=["success", "data"],
    )
    _contract(
        specs, "shipment_orders", "print", risk="high", permission="shipment.edit", receipt_permission="tool.shipment_orders.print", outputs=["success", "file_path", "updated"],
    )
    shipment_order_clear_spec = _contract(
        specs, "shipment_orders", "clear_shipment", risk="high", required=["purchase_unit"],
    )
    assert shipment_order_clear_spec.test_fixtures[0]["output"]["cleared_count"] == 3
    shipment_order_set_sequence_spec = _contract(
        specs, "shipment_orders", "set_sequence", risk="high", required_params=["sequence"],
    )
    assert shipment_order_set_sequence_spec.test_fixtures[0]["input"]["sequence"] == 12
    shipment_order_reset_sequence_spec = _contract(
        specs, "shipment_orders", "reset_sequence", risk="high", required_params=[],
    )
    assert shipment_order_reset_sequence_spec.test_fixtures[0]["output"]["sequence"] == 1
    shipment_order_clear_all_spec = _contract(
        specs, "shipment_orders", "clear_all", risk="high", permission="shipment.edit", receipt_permission="tool.shipment_orders.clear_all",
    )
    assert shipment_order_clear_all_spec.test_fixtures[0]["output"]["deleted_count"] == 5
    shipment_order_delete_spec = _contract(specs, "shipment_orders", "delete", risk="high", inputs=["id"])
    assert shipment_order_delete_spec.test_fixtures[0]["output"]["deleted_id"] == 7
    products_batch_delete_spec = _contract(specs, "products", "batch_delete", risk="high", required=["ids"])
    assert products_batch_delete_spec.test_fixtures[0]["output"]["deleted"] == 2
    print_document_spec = _contract(
        specs, "print", "print_document", risk="high", required_params=["file_path"], permission="print.label",
    )
    assert print_document_spec.test_fixtures[0]["input"]["printer_name"] == "DocPrinter"
    print_label_spec = _contract(specs, "print", "print_label", risk="high", inputs=["file_path"])
    assert print_label_spec.test_fixtures[0]["output"]["require_confirm"] is False
    print_test_spec = _contract(specs, "print", "test", risk="medium", required_params=["printer_name"])
    assert print_test_spec.test_fixtures[0]["output"]["printer_name"] == "DocPrinter"
    print_selection_spec = _contract(
        specs, "print", "save_printer_selection", risk="medium", permission="print.label",
    )
    assert print_selection_spec.test_fixtures[0]["output"]["document_printer"] == "DocPrinter"
    print_workflow_spec = _contract(
        specs, "print", "workflow_label_dispatch", risk="high", required=["model_number"],
    )
    assert print_workflow_spec.test_fixtures[0]["input"]["quantity"] == 2
    shipment_event_spec = _contract(
        specs, "business_event", "shipment_create", risk="high", outputs=["success", "event", "published"],
    )
    assert shipment_event_spec.test_fixtures[0]["output"]["published"] is True
    _contract(
        specs, "system_maintenance", "set_default_printer", risk="medium", idempotent=False, required=["printer_name"],
    )
    restore_spec = _contract(
        specs, "system_maintenance", "restore_database", risk="high", required_params=["backup_file"], timeout_seconds=120,
    )
    assert restore_spec.test_fixtures[0]["input"]["backup_file"] == "backup.sql"
    invalidate_spec = _contract(specs, "system_maintenance", "invalidate_performance_cache", risk="medium")
    assert invalidate_spec.input_schema["properties"]["keys"]["type"] == "array"
    assert invalidate_spec.test_fixtures[0]["output"]["data"]["deleted_count"] == 1


def test_build_tool_specs_v2_exposes_import_contracts_as_write_risk() -> None:
    specs = build_tool_specs_v2()

    excel_import_spec = _contract(specs, "excel_import", "import_records", risk="medium", idempotent=False)
    assert excel_import_spec.input_schema["properties"]["records"]["type"] == "array"
    assert excel_import_spec.output_schema["properties"]["imported_count"]["type"] == "integer"
    unit_products_spec = _contract(
        specs, "unit_products_import", "execute_import", risk="medium", idempotent=False, inputs=["saved_name", "unit_name"],
    )
    assert unit_products_spec.test_fixtures[0]["output"]["created_products"] == 2


def test_dataset_retrieval_only_requires_a_string_answer_but_accepts_empty_text() -> None:
    result = {
        "success": True,
        "dataset_id": "docs",
        "query": "policy",
        "chunks": [],
        "citations": [],
    }
    assert validate_tool_result("dataset_rag", "query", {**result, "answer": ""}).ok
    assert not validate_tool_result("dataset_rag", "query", result).ok
    assert not validate_tool_result("dataset_rag", "query", {**result, "answer": None}).ok


def test_build_tool_specs_v2_exposes_dataset_rag_query_contract() -> None:
    specs = build_tool_specs_v2()

    rag_spec = _contract(
        specs, "dataset_rag", "query", risk="low", idempotent=True, permission="dataset.read", outputs=["success", "dataset_id", "query", "chunks", "citations", "answer"], required=["dataset_id", "query"],
    )
    assert rag_spec.test_fixtures[0]["input"]["include_answer"] is True


def test_build_tool_specs_v2_exposes_document_generation_contract() -> None:
    specs = build_tool_specs_v2()

    document_spec = _contract(
        specs, "generate_office_document", "execute", risk="medium", idempotent=False, permission="tool.generate_office_document.execute", timeout_seconds=120, outputs=["success", "file_name", "download_url", "artifacts"],
    )
    assert document_spec.input_schema["properties"]["output_format"]["enum"] == ["docx", "xlsx"]
    assert document_spec.test_fixtures[0]["output"]["download_url"].startswith("/api/ai/kitten/document/pickup/")


def test_build_tool_specs_v2_exposes_excel_vector_contract() -> None:
    specs = build_tool_specs_v2()

    template_spec = _contract(
        specs, "template_extract", "extract", risk="low", idempotent=True, outputs=["success", "file_path", "fields", "sample_rows"], required=["file_path"],
    )
    assert template_spec.test_fixtures[0]["output"]["artifacts"][0]["artifact_type"] == "template_analysis"
    analyzer_spec = _contract(
        specs, "excel_analyzer", "analyze", risk="low", idempotent=True, outputs=["success", "file_path"], required=["file_path"],
    )
    assert analyzer_spec.test_fixtures[0]["output"]["zones"][0]["name"] == "header"
    toolkit_spec = _contract(
        specs, "excel_toolkit", "view", risk="low", idempotent=True, required_params=["file_path"], outputs=["success", "file_path"],
    )
    assert toolkit_spec.input_schema["properties"]["max_rows"]["type"] == "integer"
    assert toolkit_spec.test_fixtures[0]["output"]["row_count"] == 1
    label_spec = _contract(
        specs, "label_template_generator", "execute", risk="low", idempotent=True, timeout_seconds=120, required=["image_path"],
    )
    assert label_spec.output_schema["properties"]["code"]["type"] == "string"
    assert label_spec.test_fixtures[0]["output"]["code"].startswith("class ProductLabelTemplate")
    template_create_spec = _contract(
        specs, "document_template", "create", risk="medium", idempotent=False, cost_units=2,
    )
    assert template_create_spec.input_schema["properties"]["preview_data"]["type"] == "object"
    assert template_create_spec.output_schema["properties"]["template"]["type"] == "object"
    assert template_create_spec.test_fixtures[0]["output"]["template"]["id"] == "db:1"
    template_update_spec = _contract(
        specs, "document_template", "update", risk="medium", idempotent=False, required=["id"],
    )
    assert template_update_spec.test_fixtures[0]["output"]["template"]["name"] == "发货模板 v2"
    template_delete_spec = _contract(
        specs, "document_template", "delete", risk="high", idempotent=False, required=["id"],
    )
    assert template_delete_spec.output_schema["properties"]["deleted"]["type"] == "object"
    assert template_delete_spec.test_fixtures[0]["output"]["deleted"]["id"] == "db:1"
    index_spec = _contract(
        specs, "excel_vector_index", "execute", risk="medium", idempotent=True, read_only=False, permission="tool.excel_vector_index.execute", outputs=["success", "index_id"], required=["file_path"],
    )
    assert index_spec.policy["requires_write_approval"] is True
    assert index_spec.policy["data_scope"] == "owner"
    assert index_spec.test_fixtures[0]["output"]["excel_vector_index_id"] == "excel-index-1"
    query_spec = _contract(
        specs, "excel_vector_index", "query", risk="low", idempotent=True, required_params=["index_id", "query"], outputs=["success"],
    )
    assert query_spec.input_schema["properties"]["top_k"]["type"] == "integer"
    assert query_spec.test_fixtures[0]["output"]["hits"][0]["row"]["model_number"] == "5003"


def test_build_tool_specs_v2_exposes_ocr_contract() -> None:
    specs = build_tool_specs_v2()

    recognize_spec = _contract(specs, "ocr", "recognize", risk="low", idempotent=True, required=["file_path"])
    assert recognize_spec.output_schema["properties"]["artifacts"]["type"] == "array"
    assert recognize_spec.test_fixtures[0]["output"]["artifacts"][0]["artifact_type"] == "ocr_text"
    request_spec = _contract(
        specs, "ocr", "request", risk="low", idempotent=True, outputs=["success", "request_id", "event", "published"], required=["request_id", "image_url"],
    )
    assert request_spec.test_fixtures[0]["output"]["event"] == "ocr.requested"
    analyze_spec = _contract(specs, "ocr", "analyze", risk="low", required_params=["text"])
    assert analyze_spec.output_schema["properties"]["data"]["type"] == "object"
    combined_spec = _contract(specs, "ocr", "recognize_and_extract", required_params=["file_path"])
    assert combined_spec.output_schema["properties"]["analysis"]["type"] == "object"


def test_build_tool_specs_v2_exposes_aiopen_mcp_contracts() -> None:
    specs = build_tool_specs_v2()

    catalog_spec = _contract(
        specs, "aiopen", "api_catalog", risk="low", idempotent=True, permission="aiopen.api_catalog",
    )
    assert catalog_spec.input_schema["additionalProperties"] is False
    assert catalog_spec.test_fixtures[0]["output"]["routes"][0]["path"] == "/api/ai/chat"
    _contract(
        specs, "aiopen", "chat", risk="medium", idempotent=False, required_params=["message", "request_id"],
    )
    click = specs[("aiopen", "ui_click")]
    assert click.risk == "high" and click.idempotent is False and click.read_only is False
    snapshot = specs[("aiopen", "ui_snapshot")]
    assert snapshot.risk == "low" and snapshot.idempotent is True and snapshot.read_only is True

    valid_ui_type = validate_tool_call(
        "aiopen",
        "ui_type",
        {"session_id": "screen-session-1", "selector": "#message", "text": "hello"},
    )
    assert valid_ui_type.ok is True

    invalid_ui_type = validate_tool_call("aiopen", "ui_type", {"selector": "#message"})
    assert invalid_ui_type.ok is False
    assert invalid_ui_type.error_code == "schema_validation_failed"
    assert "text" in invalid_ui_type.message

    upload = specs[("aiopen", "ui_upload")].contract_samples[0]["input"]
    assert upload["files"][0] == {
        "name": "sample.txt",
        "text": "AIOPEN upload sample",
        "type": "text/plain",
    }
    assert validate_tool_call("aiopen", "ui_upload", upload).ok
    invalid_upload = validate_tool_call(
        "aiopen", "ui_upload", {"session_id": "screen-session-1", "files": [{"text": "sample"}]}
    )
    assert not invalid_upload.ok
    assert "name" in invalid_upload.message


def test_build_tool_specs_v2_provides_fixture_for_every_registry_action() -> None:
    specs = build_tool_specs_v2()

    assert specs
    assert all(spec.test_fixtures for spec in specs.values())
    assert specs[("customers", "query")].test_fixtures[0]["input"] == {}


def test_validate_tool_call_rejects_missing_params_and_raw_sql() -> None:
    missing = validate_tool_call("business_db", "read", {})
    assert missing.ok is False
    assert missing.error_code == "schema_validation_failed"
    assert "entity" in missing.message

    raw_sql = validate_tool_call("business_db", "read", {"entity": "products", "sql": "select 1"})
    assert raw_sql.ok is False
    assert raw_sql.error_code == "unsafe_raw_sql"

    valid = validate_tool_call("business_db", "read", {"entity": "products", "keyword": "5003"})
    assert valid.ok is True
    assert valid.spec is not None


def test_validate_tool_call_checks_schema_types() -> None:
    invalid = validate_tool_call(
        "business_db",
        "write",
        {"entity": "customers", "operation": "create", "payload": "not dict"},
    )

    assert invalid.ok is False
    assert invalid.error_code == "schema_validation_failed"
    assert "payload" in invalid.message


def test_validate_tool_call_rejects_invalid_document_format() -> None:
    invalid = validate_tool_call(
        "generate_office_document",
        "execute",
        {"user_request": "生成合同", "output_format": "pdf"},
    )

    assert invalid.ok is False
    assert invalid.error_code == "schema_validation_failed"
    assert "output_format" in invalid.message


def test_validate_tool_result_checks_output_schema() -> None:
    valid = validate_tool_result(
        "generate_office_document",
        "execute",
        {
            "success": True,
            "file_name": "contract.docx",
            "download_url": "/api/ai/kitten/document/pickup/token",
            "artifacts": [{"artifact_type": "office_document"}],
        },
    )
    assert valid.ok is True

    invalid = validate_tool_result(
        "generate_office_document",
        "execute",
        {"success": True, "file_name": "contract.docx"},
    )
    assert invalid.ok is False
    assert invalid.error_code == "output_schema_validation_failed"
    assert "download_url" in invalid.message


@pytest.mark.parametrize(
    "payload, accepted",
    [
        ({"success": False, "message": "temporary database error"}, True),
        ({"success": True, "data": []}, True),
        ({"success": True, "data": {}}, False),
        ({"success": True, "data": None}, False),
        ({"success": True}, False),
    ],
)
def test_business_read_empty_data_is_present_but_still_typed(payload, accepted):
    assert validate_tool_result("business_db", "read", payload).ok is accepted


def test_validate_tool_spec_fixtures_pass_for_all_registry_actions() -> None:
    assert validate_tool_spec_fixtures() == {}


@pytest.mark.parametrize(
    "file_path, valid",
    [
        ("sample.csv", True),
        ("sample.xlsx", True),
        ("reports/sample.CsV", True),
        ("reports/sample.XlSx", True),
        ("sample.xls", False),
        ("sample.csv.exe", False),
        (".xlsx", False),
        ("reports/.xlsx", False),
        ("reports/", False),
    ],
)
def test_excel_export_contract_accepts_supported_file_names(file_path, valid):
    from app.application.excel_export_limits import export_input_error

    payload = {"file_path": file_path, "rows": [{"a": 1}]}
    result = validate_tool_call("excel_analysis", "export", payload)
    assert result.ok is valid, result.message
    assert (export_input_error(payload) is None) is valid


@pytest.mark.parametrize(
    ("action", "field", "invalid"),
    [
        ("read", "expected_sha256", "a" * 63),
        ("read", "expected_sha256", "g" * 64),
        ("export", "file_path", "result.xls"),
        ("export", "file_path", "result.xlsx.zip"),
    ],
)
def test_workbook_contract_examples_keep_native_hash_and_export_suffix_constraints(
    action, field, invalid
):
    from jsonschema import Draft202012Validator

    spec = get_tool_action_spec("excel_analysis", action)
    assert spec is not None and spec.contract_samples
    input_validator = Draft202012Validator(spec.input_schema)
    output_validator = Draft202012Validator(spec.output_schema)
    for sample in spec.contract_samples:
        assert input_validator.is_valid(sample["input"])
        assert output_validator.is_valid(sample["output"])
        assert validate_tool_call("excel_analysis", action, sample["input"]).ok
        changed = {**sample["input"], field: invalid}
        assert not input_validator.is_valid(changed)
        assert not validate_tool_call("excel_analysis", action, changed).ok


def test_get_tool_action_spec_normalizes_action_alias() -> None:
    spec = get_tool_action_spec("employee", "run")
    assert spec is not None
    assert spec.action == "execute"


def _dispatch(**options):
    return patch("app.application.facades.tools_facade.execute_registered_workflow_tool", **options)


def _office_step(node_id="write", **options):
    return AgentStep(
        node_id=node_id,
        tool_id="generate_office_document",
        action="execute",
        params={"user_request": "Generate a contract", "output_format": "docx"},
        **options,
    )


def _product_read_step(params):
    return AgentStep(
        node_id="n1",
        tool_id="business_db",
        action="read",
        params=params,
        risk="low",
        idempotent=True,
    )


def test_agent_tool_executor_validates_before_registered_dispatch() -> None:
    step = _product_read_step({})
    with _dispatch() as execute:
        result = AgentToolExecutor().execute(step, runtime_context={"run_id": "run_1"})

    assert result["success"] is False
    assert result["error_code"] == "schema_validation_failed"
    execute.assert_not_called()


def test_agent_tool_executor_enforces_registered_output_schema() -> None:
    step = _office_step("n1", risk="medium", idempotent=False)
    with _dispatch(return_value={"success": True, "file_name": "contract.docx"}) as execute:
        result = AgentToolExecutor().execute(
            step, runtime_context={"run_id": "run_1", "idempotency_key": "output-schema-contract"}
        )

    assert result["success"] is False
    assert result["error_code"] == "output_schema_validation_failed"
    assert result["tool_id"] == "generate_office_document"
    assert result["action"] == "execute"
    assert "download_url" in result["message"]
    assert result["output_keys"] == ["file_name", "success"]
    execute.assert_called_once()


@pytest.mark.parametrize("key", [None, "", "   "])
def test_non_idempotent_tool_requires_stable_identity_before_any_effect(key) -> None:
    step = _office_step()
    context = {"run_id": "original-run", "idempotency_key": key}
    with _dispatch() as dispatch:
        result = AgentToolExecutor().execute(step, runtime_context=context)
    dispatch.assert_not_called()
    assert result["error_code"] == "task_identity_required"
    assert result["execution_status"] == "not_started" and result["retryable"] is False
    assert result["execution"] == {"outcome": "not_executed", "committed": False}


@pytest.mark.parametrize("state", ["waiting_approval", "waiting_auth", "waiting_input", "paused"])
@pytest.mark.parametrize("unknown", [False, "summary", "code"])
def test_executor_retains_known_wait_across_process_memory_loss(
    tmp_path, monkeypatch, state, unknown
):
    from app.application.agent_orchestrator import tool_permission as permissions

    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "claims.sqlite"))
    permissions.clear_idempotent_replay_for_tests()
    receipt = {"success": False, "status": state, "request_id": "original-request"}
    if unknown == "summary":
        receipt.update(
            success=True,
            file_name="contract.docx",
            download_url="/api/ai/kitten/document/pickup/fixture",
            artifacts=[{"artifact_type": "office_document"}],
        )
        receipt["execution"] = {"outcome": "unknown", "committed": False}
    elif unknown == "code":
        receipt["error_code"] = "tool_timeout_unknown"
    step = _office_step()
    context = {"tenant_id": "421", "run_id": "original-run", "idempotency_key": "known-wait"}
    with _dispatch(return_value=receipt) as dispatch:
        first = AgentToolExecutor().execute(step, runtime_context=context)
        permissions.drop_process_idempotency_memory()
        replay = AgentToolExecutor().execute(step, runtime_context=context)
    dispatch.assert_called_once()
    assert first == replay
    assert first["status"] == state and first["success"] is False and first["retryable"] is False
    assert first["request_id"] == "original-request"
    if unknown:
        assert first["outcome"] == "unknown" and first["reconciliation_required"] is True
    else:
        assert first.get("outcome") != "unknown" and not first.get("reconciliation_required")


def test_agent_tool_executor_rejects_non_object_tool_result(trusted_actor, monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["product.view"])
    step = _product_read_step({"entity": "products"})
    with _dispatch(return_value="not-json-object"):
        result = AgentToolExecutor().execute(
            step, runtime_context={**actor.context, "run_id": "run_1"}
        )

    assert result["success"] is False
    assert result["error_code"] == "tool_result_not_object"
    assert result["tool_id"] == "business_db"
    assert result["action"] == "read"


@pytest.mark.parametrize(
    "mutation, uncertainty, unknown_io",
    [
        (False, {}, False),
        (False, {"outcome": "unknown"}, False),
        (False, {"requires_reconciliation": True}, False),
        (False, {"execution_status": "timeout"}, False),
        (False, {"outcome_unknown": True}, False),
        (False, {"error_code": "upstream_outcome_unknown"}, False),
        (False, {"result": {"status": "accepted"}}, False),
        (False, {"execution": {"outcome": "unknown", "committed": False}}, False),
        (
            False,
            {
                "outcome": "known",
                "reconciliation_required": False,
                "execution": {"outcome": "unknown", "committed": False},
            },
            False,
        ),
        (False, {}, True),
        (True, {}, False),
    ],
)
def test_schema_failure_only_releases_a_certain_read_claim(
    monkeypatch, tmp_path, trusted_actor, mutation, uncertainty, unknown_io
):
    import time
    from types import SimpleNamespace

    from app.application.agent_orchestrator import tool_permission
    from app.application.agent_orchestrator.tool_executor import execute_with_tool_deadline
    from app.application.tool_execution_deadline import invocation_deadline

    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "claims.sqlite"))
    monkeypatch.delenv("XCAGI_AGENT_TOOL_HARD_TIMEOUT_REQUIRED", raising=False)
    step = AgentStep(
        node_id="schema-contract",
        tool_id="generate_office_document" if mutation else "business_db",
        action="execute" if mutation else "read",
        params={"user_request": "Create a contract", "output_format": "docx"}
        if mutation
        else {"entity": "products"},
    )
    context = {"task_id": "schema-contract", "idempotency_key": "original-call"}
    if not mutation:
        monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
        context.update(trusted_actor(permissions=["product.view"]).context)
    executor = SimpleNamespace(execute=AgentToolExecutor().execute)
    unknown = mutation or bool(uncertainty) or unknown_io
    raw_output = {"success": True, **uncertainty}

    def output(*_args):
        if unknown_io:
            with invocation_deadline(time.monotonic() + 60) as budget:
                budget.uncertain.append({"kind": "http_timeout", "method": "GET"})
        return raw_output

    with _dispatch(side_effect=output) as dispatch:
        result = execute_with_tool_deadline(
            executor, step, runtime_context=context, timeout_seconds=60
        )
        evidence = result.get("reconciliation_evidence", result)
        assert evidence["error_code"] == "output_schema_validation_failed"
        assert evidence["raw_error_code"] == raw_output.get("error_code")
        assert result["success"] is False
        if unknown_io:
            assert result["error_code"] == "tool_timeout_unknown"
            assert result["io_reconciliation"] == [{"kind": "http_timeout", "method": "GET"}]
        elif not unknown:
            assert "reconciliation_evidence" not in result
        if unknown:
            assert result["outcome"] == "unknown" and result["retryable"] is False
            assert result["reconciliation_required"] is True
            if not unknown_io:
                assert result["error_code"] == "output_schema_validation_failed"
            tool_permission.drop_process_idempotency_memory()
            replay = execute_with_tool_deadline(
                executor, step, runtime_context=context, timeout_seconds=60
            )
            assert replay["outcome"] == "unknown" and replay["retryable"] is False
            assert replay["reconciliation_required"] is True
            assert replay["error_code"] == "output_schema_validation_failed"
            assert replay["raw_error_code"] == evidence["raw_error_code"]
            assert replay.get("reconciliation_evidence", replay) == evidence
        else:
            assert result["message"] == "工具输出 缺少字段：data"
            assert not result.get("reconciliation_required") and result.get("outcome") != "unknown"
        dispatch.assert_called_once()


def _analysis_step(writes):
    params = {"file_path": "source.xlsx"}
    if writes:
        params["output_json"] = "analysis.json"
    return AgentStep(node_id="analyze", tool_id="excel_analyzer", action="analyze", params=params)


@pytest.mark.parametrize("writes", [False, True])
def test_conditional_read_identity_matches_the_validated_params(trusted_actor, writes):
    actor = trusted_actor(permissions=["tool.excel_analyzer.analyze"])
    step = _analysis_step(writes)
    with (
        _dispatch(return_value={"success": True, "file_path": "source.xlsx"}) as dispatch,
        patch("app.application.agent_orchestrator.task_dispatcher.note_open_effect") as marker,
    ):
        result = AgentToolExecutor().execute(step, runtime_context=actor.context)
    marker.assert_not_called()
    if writes:
        dispatch.assert_not_called()
        assert result["error_code"] == "task_identity_required"
        assert result["execution"] == {"outcome": "not_executed", "committed": False}
    else:
        dispatch.assert_called_once()
        assert result["success"] is True


@pytest.mark.parametrize(
    "writes, failure, uncertain",
    [
        (False, "transport", False),
        (False, "schema", False),
        (False, "schema_unknown", True),
        (False, "unknown", True),
        (True, "transport", True),
        (True, "schema", True),
    ],
)
def test_conditional_read_preserves_transport_and_schema_receipt_contracts(
    monkeypatch, tmp_path, trusted_actor, writes, failure, uncertain
):
    import httpx

    from app.application.agent_orchestrator import tool_permission

    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "claims.sqlite"))
    actor = trusted_actor(permissions=["tool.excel_analyzer.analyze"])
    step = _analysis_step(writes)
    context = {**actor.context, "run_id": "original-run", "idempotency_key": "original-analysis"}
    raw = {"success": True, "outcome": "known", "reconciliation_required": False}
    if failure.endswith("unknown"):
        raw["execution"] = {"outcome": "unknown", "committed": False}
    if failure == "unknown":
        raw["file_path"] = "source.xlsx"
    with (
        _dispatch(
            side_effect=httpx.ConnectError("connection unavailable")
            if failure == "transport"
            else None,
            return_value=raw,
        ) as dispatch,
        patch("app.application.agent_orchestrator.task_dispatcher.note_open_effect") as marker,
    ):
        result = AgentToolExecutor().execute(step, runtime_context=context)
        assert marker.call_count == int(writes)
        assert result["success"] is False
        if uncertain:
            assert result["outcome"] == "unknown" and result["retryable"] is False
            assert result["reconciliation_required"] is True
            tool_permission.drop_process_idempotency_memory()
            replay = AgentToolExecutor().execute(step, runtime_context=context)
            assert replay == result
        else:
            assert result.get("outcome") != "unknown" and not result.get("reconciliation_required")
            if failure == "transport":
                assert result["error_code"] == "tool_unavailable" and result["retryable"] is True
        if failure.startswith("schema"):
            assert result["error_code"] == "output_schema_validation_failed"
        dispatch.assert_called_once()


@pytest.mark.parametrize(
    "value, valid",
    [
        ("a@b.c", True),
        ("first+tag@example.co.uk", True),
        ("a@b..c", True),
        ("@b.c", False),
        ("a@.c", False),
        ("a@b.", False),
        ("a@b", False),
        ("a@@b.c", False),
        ("a b@c.d", False),
        ("a@b.c\n", False),
    ],
)
def test_email_contract_keeps_validation_semantics(value, valid):
    assert (_string_constraint_error("email", value, {"format": "email"}) == "") is valid


def test_required_empty_array_is_present_and_a_missing_key_is_not():
    from app.application.agent_orchestrator.tool_spec import _validate_schema_payload

    schema = {
        "type": "object",
        "required": ["rows"],
        "properties": {"rows": {"type": "array", "items": {"type": "object"}}},
    }
    ok, message = _validate_schema_payload(schema, {"rows": []}, subject="LLM 输出")
    assert ok and message == ""
    ok, message = _validate_schema_payload(schema, {}, subject="LLM 输出")
    assert not ok and message == "LLM 输出 缺少字段：rows"


def test_finance_reference_id_accepts_the_numeric_order_id():
    params = {
        "transaction_type": "receivable",
        "amount": 200,
        "reference_type": "sales_order",
        "reference_id": 3,
    }
    result = validate_tool_call("finance", "create_transaction", params)
    assert result.ok, result.message


def test_email_contract_rejects_long_invalid_input_without_backtracking():
    started = perf_counter()
    assert _string_constraint_error("email", "x@" + "!" * 50_000, {"format": "email"})
    assert perf_counter() - started < 1


@pytest.mark.parametrize("tool,action,permission", [
    ("materials", "list", "material.view"), ("materials", "query", "material.view"),
    ("materials", "batch_delete", "material.edit"), ("materials", "clear", "material.edit"),
    ("template_preview", "list", "elt.read"), ("template_preview", "create", "elt.template.manage"),
    ("document_template", "delete", "elt.template.manage"), ("document_template", "clear", "elt.template.manage"),
    ("customers", "clear", "customer.edit"), ("products", "clear", "product.edit"),
    ("shipment_records", "clear", "shipment.edit"),
])
def test_registered_business_permissions(monkeypatch, tool, action, permission):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    spec = get_tool_action_spec(tool, action)
    assert spec.permission == permission
    if tool in {"template_preview", "document_template"}:
        assert permission in {item["code"] for item in DEFAULT_PERMISSIONS}
    if (tool, action) == ("customers", "clear"):
        assert spec.input_schema["required"] == []


def test_business_db_read_materials_accepts_material_view(trusted_actor, monkeypatch):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["material.view"])

    allowed = actor_tool_denial("business_db", "read", actor.context, {"entity": "materials"})
    denied = actor_tool_denial("business_db", "read", actor.context, {"entity": "customers"})

    assert allowed is None
    assert denied is not None and denied["error_code"] == "tool_permission_denied"


def test_shipment_order_generate_keeps_owned_tenant_authority(trusted_actor, monkeypatch):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    spec = get_tool_action_spec("shipment_orders", "generate")
    assert spec.permission == "shipment.create"
    assert spec.policy.get("data_scope") != "legacy_global"
    actor = trusted_actor(permissions=["shipment.create"])
    assert actor_tool_denial("shipment_orders", "generate", actor.context, {}) is None
    viewer = trusted_actor(permissions=["shipment.view"], role="viewer")
    denied = actor_tool_denial("shipment_orders", "generate", viewer.context, {})
    assert denied is not None and denied["reason"] == "permission_denied"


@pytest.mark.parametrize(
    "tool_id,action,permission",
    [
        ("shipment_records", "create", "shipment.edit"),
        ("shipment_records", "update", "shipment.edit"),
        ("shipment_records", "delete", "shipment.edit"),
        ("shipment_orders", "generate", "shipment.create"),
        ("shipment_orders", "generate_batch", "shipment.create"),
        ("shipment_orders", "print", "shipment.edit"),
        ("shipment_orders", "clear_shipment", "shipment.edit"),
        ("shipment_orders", "set_sequence", "shipment.edit"),
        ("shipment_orders", "reset_sequence", "shipment.edit"),
        ("shipment_orders", "clear_all", "shipment.edit"),
        ("shipment_orders", "delete", "shipment.edit"),
    ],
)
def test_shipment_action_permissions_use_the_live_seeded_business_grant(
    trusted_actor, monkeypatch, tool_id, action, permission
):
    from app.services.tools_execution.registry import get_workflow_tool_registry

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    assert permission in {row["code"] for row in DEFAULT_PERMISSIONS}
    assert get_workflow_tool_registry()[tool_id]["actions"][action]["permission"] == permission
    assert get_tool_action_spec(tool_id, action).permission == permission
    editor = trusted_actor(permissions=[permission])
    viewer = trusted_actor(role="viewer", permissions=["shipment.view"])
    assert actor_tool_denial(tool_id, action, editor.context, {}) is None
    denial = actor_tool_denial(tool_id, action, viewer.context, {})
    assert denial is not None and denial["reason"] == "permission_denied"


def test_dynamic_mod_examples_keep_schema_order_and_isolate_mutable_defaults():
    schema = {
        "properties": {
            "lines": {"default": [{"qty": 1}]},
            "ids": {"anyOf": [{"enum": ["first", "second"]}]},
            "hash": {"pattern": "^[a-f0-9]{64}$"},
        },
        "required": ["other", "ids"],
    }
    row = _default_fixture("mod", "check", schema, {})[0]
    assert list(row["input"]) == ["lines", "ids", "hash", "other"]
    assert row["input"]["ids"] == "first" and len(row["input"]["hash"]) == 64
    row["input"]["lines"].clear()
    assert _default_fixture("mod", "check", schema, {})[0]["input"]["lines"] == [{"qty": 1}]


@pytest.mark.parametrize("field", ["employee_id", "pack_id", "tool_name", "id"])
def test_employee_identity_and_workbook_conditions_agree(field):
    from xcagi_core import employee_payload, requested_employee

    from app.application.agent_orchestrator.tool_spec_data import (
        workbook_input_schemas,
    )
    from app.domain.workbook_write_contract import WORKBOOK_WRITE_INPUT, WORKBOOK_WRITER

    params = {field: f" {WORKBOOK_WRITER} ", "task": "edit", "x": 1, "input": {"x": 2}}
    assert requested_employee(params) == WORKBOOK_WRITER
    assert employee_payload(params) == {"x": 2}
    employee = workbook_input_schemas()["employee", "execute"]
    writer = employee["allOf"][0]
    assert writer["then"]["properties"]["input"] is WORKBOOK_WRITE_INPUT
    assert any(item["properties"].get(field) == {"const": WORKBOOK_WRITER}
               for item in writer["if"]["anyOf"])
    params["employee_id"] = "primary"
    assert requested_employee(params) == "primary"
