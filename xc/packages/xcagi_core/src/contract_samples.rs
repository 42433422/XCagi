//! Ordered runtime examples for XCAGI action contracts and planner prompts.
use serde_json::{json, Value};

fn sample(name: &str, input: Value, fields: Value) -> Value {
    let mut example = json!({"name": name, "input": input, "output": {"success": true}});
    // The OCR request example explicitly overrides success with false.
    if let Value::Object(fields) = fields {
        for (key, value) in fields {
            example["output"][key] = value;
        }
    }
    example
}

pub fn catalog() -> Vec<(&'static str, &'static str, Vec<Value>)> {
    // Keep the declared action order, including non-adjacent business events.
    let mut rows = Vec::new();
    macro_rules! tool {
        ($tool:literal, $($action:literal => $([$name:literal, $input:tt, $output:tt]),+;)+) => {
            $(rows.push(($tool, $action, vec![$(sample($name, json!($input), json!($output))),+])));+
        };
    }
    let order = json!({
        "customer_name": "测试客户",
        "items": [{"model_number": "A100", "quantity": 2, "unit_price": 50}]
    });
    let preview = json!({
        "run_id": "sample-preview",
        "preview_revision": "a".repeat(64)
    });
    let template = json!({"file_path": "/tmp/template.xlsx", "sheet_name": "Sheet1"});
    let backup = json!({"backup_file": "backup.sql"});
    tool!("desktop_automation",
        "computer_execute" =>
            ["verify_browser_page",
                {
                    "request_id": "computer-example-1",
                    "target": "browser",
                    "steps": [{"action": "navigate", "url": "https://example.com/"}],
                    "verification": {"kind": "url", "expected": "https://example.com/"}
                },
                {"executed": true, "verified": true, "request_id": "computer-example-1"}];
    );
    tool!("browser",
        "observe" =>
            ["read_approved_site",
                {"url": "https://example.com"},
                {"outcome": "observed", "verified": false, "snapshot": "- heading: Example"}];
        "execute" =>
            ["submit_and_read_receipt",
                {
                    "url": "https://example.com/orders",
                    "steps": [{"action": "click", "locator": {"role": "button", "name": "提交"}}],
                    "verify": [
                        {
                            "kind": "text",
                            "locator": {"selector": "#receipt"},
                            "expected": "提交成功"
                        }
                    ]
                },
                {
                    "outcome": "succeeded",
                    "verified": true,
                    "verification": [{"kind": "text", "status": "passed"}]
                }];
    );
    tool!("sales",
        "create_order" =>
            ["confirmed_named_order",
                order,
                {"data": {"id": 1, "state": "confirmed", "total_amount": 100}}];
        "quote" => ["named_quote", order, {"data": {"id": 1, "total_amount": 100}}];
    );
    tool!("business_db",
        "read" =>
            ["read_products_by_keyword",
                {"entity": "products", "keyword": "5003"},
                {"data": [{"model_number": "5003", "name": "sample product"}]}];
        "write" =>
            ["create_customer",
                {
                    "entity": "customers",
                    "operation": "create",
                    "payload": {"unit_name": "Acme Trading"}
                },
                {"message": "customer created", "data": {"id": "cust_1"}}];
    );
    tool!("customers",
        "create" =>
            ["create_customer_route",
                {
                    "unit_name": "星光贸易",
                    "contact_person": "张三",
                    "contact_phone": "13900000000",
                    "contact_address": "上海"
                },
                {"data": {"id": 7, "unit_name": "星光贸易", "contact_person": "张三"}}];
        "update" =>
            ["update_customer_route",
                {"id": 7, "unit_name": "星光贸易二部", "contact_person": "李四"},
                {"data": {"id": 7, "unit_name": "星光贸易二部", "contact_person": "李四"}}];
        "delete" => ["delete_customer_route", {"id": 7}, {"message": "已删除"}];
        "batch_delete" =>
            ["batch_delete_customer_route",
                {"ids": [7, "bad", 8]},
                {"message": "已删除 2 条", "deleted": 2, "skipped": ["bad"]}];
    );
    tool!("products",
        "create" =>
            ["create_product",
                {"name_or_model": "5003", "unit_name": "星光贸易", "unit_price": 12.5},
                {"created": true, "raw": {"success": true, "data": {"id": 7, "model_number": "5003"}}}];
        "update" =>
            ["update_product",
                {"id": 7, "name": "5003 v2"},
                {"data": {"id": 7, "name": "5003 v2"}}];
        "delete" => ["delete_product", {"id": 7}, {"message": "产品删除成功"}];
        "batch_create" =>
            ["batch_create_products",
                {"products": [{"name": "5003", "unit_price": 12.5}]},
                {"data": {"success_count": 1, "failed_count": 0}}];
        "batch_delete" =>
            ["batch_delete_products",
                {"ids": [7, 8]},
                {"message": "已删除 2 条", "deleted": 2, "skipped": []}];
    );
    tool!("materials",
        "create" =>
            ["create_material",
                {"name": "树脂", "material_code": "R-001", "min_quantity": 12},
                {"message": "创建成功", "data": {"id": 1, "name": "树脂"}}];
        "update" =>
            ["update_material",
                {"id": 1, "name": "树脂 v2"},
                {"message": "更新成功", "data": {"id": 1, "name": "树脂 v2"}}];
        "delete" => ["delete_material", {"id": 1}, {"message": "删除成功", "data": {"id": 1}}];
        "batch_delete" =>
            ["batch_delete_materials",
                {"ids": [1, 2]},
                {"message": "已删除 2 条记录", "deleted_count": 2}];
    );
    tool!("inventory",
        "create_storage_location" =>
            ["create_storage_location", {"warehouse_id": 1, "code": "A-01"}, {"id": 11}];
        "update_storage_location" =>
            ["update_storage_location",
                {"location_id": 11, "status": "full"},
                {"data": {"id": 11, "status": "full"}}];
        "create_warehouse" =>
            ["create_warehouse", {"name": "主仓"}, {"data": {"id": 1, "name": "主仓"}}];
        "update_warehouse" =>
            ["update_warehouse",
                {"warehouse_id": 1, "name": "副仓"},
                {"data": {"id": 1, "name": "副仓"}}];
        "delete_warehouse" => ["delete_warehouse", {"warehouse_id": 1}, {"message": "deleted"}];
        "stock_in" =>
            ["inventory_stock_in",
                {"product_id": 1, "warehouse_id": 2, "quantity": 3.0},
                {"data": {"transaction_type": "in"}}];
        "stock_out" =>
            ["inventory_stock_out",
                {"product_id": 1, "warehouse_id": 2, "quantity": 1.0},
                {"data": {"transaction_type": "out"}}];
        "transfer" =>
            ["inventory_transfer",
                {"product_id": 1, "from_warehouse_id": 1, "to_warehouse_id": 2, "quantity": 1.0},
                {"data": {"transaction_type": "transfer"}}];
    );
    tool!("purchase",
        "create_supplier" =>
            ["create_purchase_supplier",
                {"name": "星光供应商", "contact_person": "张三"},
                {"message": "创建成功", "data": {"id": 1, "name": "星光供应商"}}];
        "update_supplier" =>
            ["update_purchase_supplier",
                {"supplier_id": 1, "status": "active"},
                {"message": "更新成功", "data": {"id": 1, "status": "active"}}];
        "delete_supplier" =>
            ["delete_purchase_supplier", {"supplier_id": 1}, {"message": "删除成功"}];
        "create_order" =>
            ["create_purchase_order",
                {"supplier_id": 1, "items": [{"product_id": 2, "quantity": 3}]},
                {"message": "创建成功", "data": {"id": 9, "status": "draft"}}];
        "update_order" =>
            ["update_purchase_order",
                {"order_id": 9, "remark": "调整交期"},
                {"message": "更新成功", "data": {"id": 9, "remark": "调整交期"}}];
        "approve_order" =>
            ["approve_purchase_order",
                {"order_id": 9, "approver": "manager"},
                {"message": "审批成功", "data": {"id": 9, "status": "approved"}}];
        "cancel_order" =>
            ["cancel_purchase_order",
                {"order_id": 9},
                {"message": "取消成功", "data": {"id": 9, "status": "cancelled"}}];
        "create_inbound" =>
            ["create_purchase_inbound",
                {"order_id": 9, "items": [{"product_id": 2, "quantity": 3}]},
                {"message": "入库成功", "data": {"id": 5, "order_id": 9}}];
    );
    tool!("finance",
        "create_transaction" =>
            ["create_finance_transaction",
                {"transaction_type": "expense", "amount": 128.5, "description": "运费"},
                {"data": {"id": 31, "transaction_type": "expense", "amount": 128.5}}];
        "update_transaction" =>
            ["update_finance_transaction",
                {"transaction_id": 31, "status": "paid"},
                {"data": {"id": 31, "status": "paid"}}];
        "delete_transaction" =>
            ["delete_finance_transaction", {"transaction_id": 31}, {"message": "凭证已删除"}];
    );
    tool!("employee",
        "list" =>
            ["list_available_employees",
                {},
                {"data": [{"employee_id": "quote-agent", "name": "报价员工"}]}];
        "execute" =>
            ["execute_quote_employee",
                {
                    "employee_id": "quote-agent",
                    "task": "Prepare a quote",
                    "input": {"customer": "Acme Trading"}
                },
                {
                    "message": "employee run accepted",
                    "employee_id": "quote-agent",
                    "data": {"status": "accepted", "execution_status": "accepted"}
                }];
        "context" =>
            ["read_quote_employee_context",
                {
                    "employee_id": "quote-agent",
                    "task": "Summarize the customer account context",
                    "input": {}
                },
                {
                    "message": "员工协作上下文已生成",
                    "employee_id": "quote-agent",
                    "data": {"result": {"summary": "当前客户账户上下文"}}
                }];
    );
    tool!("elt_import",
        "execute" =>
            ["execute_reviewed_preview",
                preview,
                {"data": {"run_id": "sample-preview", "status": "completed", "executed_rows": 1}}];
    );
    tool!("excel_import",
        "execute_import" =>
            ["execute_reviewed_import",
                preview,
                {
                    "message": "import completed",
                    "imported_count": 1,
                    "data": {"run_id": "sample-preview"}
                }];
        "import_records" =>
            ["import_structured_records",
                {
                    "records": [{"unit_name": "Acme Trading", "model_number": "5003"}],
                    "source": "agent_fixture"
                },
                {"message": "records imported", "imported_count": 1, "data": {"records": 1}}];
    );
    tool!("unit_products_import",
        "execute_import" =>
            ["import_unit_products_db",
                {
                    "saved_name": "unit-products.db",
                    "unit_name": "Acme Trading",
                    "skip_duplicates": true
                },
                {
                    "message": "unit products imported",
                    "created_customers": 1,
                    "created_products": 2,
                    "data": {"unit_name": "Acme Trading"}
                }];
    );
    tool!("template_extract",
        "extract" =>
            ["extract_excel_template_structure",
                {"file_path": "/tmp/shipment-template.xlsx", "sheet_name": "出货"},
                {
                    "file_path": "/tmp/shipment-template.xlsx",
                    "sheet_names": ["出货"],
                    "fields": [{"label": "客户", "type": "dynamic"}],
                    "sample_rows": [{"客户": "ACME Trading"}],
                    "grid_preview": {"rows": [["客户"], ["ACME Trading"]]},
                    "grid_style_cache": {"cells": {}},
                    "sheets": [{"sheet_name": "出货"}],
                    "artifacts": [
                        {
                            "artifact_type": "template_analysis",
                            "name": "shipment-template.xlsx"
                        }
                    ]
                }];
    );
    tool!("business_event",
        "print_label" =>
            ["submit_business_print_label_event",
                {
                    "job_id": "print-job-1",
                    "document_name": "发货标签.pdf",
                    "printer_id": "default",
                    "copies": 1
                },
                {"job_id": "print-job-1", "event": "print.job.submitted"}];
        "inventory_update" =>
            ["submit_business_inventory_update_event",
                {
                    "product_id": "sku-1",
                    "warehouse_id": "main",
                    "delta": -2,
                    "reason": "shipment",
                    "new_quantity": 18
                },
                {"event": "inventory.changed"}];
    );
    tool!("shipment_records",
        "create" =>
            ["create_shipment_record",
                {
                    "unit_name": "星光贸易",
                    "products": [
                        {
                            "name": "5003",
                            "quantity_tins": 2,
                            "tin_spec": 10,
                            "unit_price": 3.5,
                            "amount": 70
                        }
                    ],
                    "contact_person": "张三",
                    "contact_phone": "13900000000"
                },
                {"message": "出货记录已创建", "data": {"id": 7, "unit_name": "星光贸易"}}];
        "update" =>
            ["update_shipment_record",
                {"id": 7, "unit_name": "星光贸易", "status": "printed"},
                {"message": "出货记录已更新", "data": {"id": 7, "status": "printed"}}];
        "delete" =>
            ["delete_shipment_record", {"id": 7}, {"message": "出货记录已删除", "deleted_count": 1}];
    );
    tool!("shipment_orders",
        "generate" =>
            ["generate_shipment_order",
                {"unit_name": "星光贸易", "products": [{"name": "5003", "qty": 2}], "date": "2026-06-19"},
                {
                    "file_path": "/tmp/shipment.xlsx",
                    "doc_name": "shipment.xlsx",
                    "record_id": 7,
                    "order_id": 7
                }];
        "generate_batch" =>
            ["generate_shipment_order_batch",
                {"shipments": [{"unit_name": "星光贸易", "products": [{"name": "5003", "qty": 2}]}]},
                {"data": {"processed": 1, "total": 1, "errors": []}}];
        "print" =>
            ["mark_shipment_order_printed",
                {"file_path": "/tmp/shipment.xlsx", "order_id": 7, "printer_name": "HP"},
                {
                    "message": "已标记为已打印",
                    "file_path": "/tmp/shipment.xlsx",
                    "updated": true,
                    "printed_at": "2026-06-19T10:00:00"
                }];
        "clear_shipment" =>
            ["clear_shipment_orders_for_unit",
                {"purchase_unit": "星光贸易"},
                {"message": "已清空星光贸易的发货记录", "purchase_unit": "星光贸易", "cleared_count": 3}];
        "set_sequence" =>
            ["set_shipment_order_sequence",
                {"sequence": 12},
                {"message": "序号已设置为 12", "sequence": 12}];
        "reset_sequence" =>
            ["reset_shipment_order_sequence", {}, {"message": "序号已重置", "sequence": 1}];
        "clear_all" =>
            ["clear_all_shipment_orders", {}, {"message": "已清空所有发货单", "deleted_count": 5}];
        "delete" =>
            ["delete_shipment_order",
                {"id": 7, "order_number": "7"},
                {"message": "订单 7 已删除", "deleted_id": 7}];
    );
    tool!("print",
        "print_document" =>
            ["print_document_route",
                {
                    "file_path": "/tmp/document.pdf",
                    "printer_name": "DocPrinter",
                    "use_automation": false
                },
                {
                    "message": "文档已提交打印",
                    "file_path": "/tmp/document.pdf",
                    "printer_name": "DocPrinter",
                    "status": "printed"
                }];
        "print_label" =>
            ["print_label_route",
                {"file_path": "/tmp/label.png", "printer_name": "LabelPrinter", "copies": 2},
                {
                    "message": "标签已打印",
                    "file_path": "/tmp/label.png",
                    "printer_name": "LabelPrinter",
                    "copies": 2,
                    "status": "printed",
                    "require_confirm": false
                }];
        "test" =>
            ["test_printer_route",
                {"printer_name": "DocPrinter"},
                {"message": "测试页已发送", "printer_name": "DocPrinter", "status": "printed"}];
        "save_printer_selection" =>
            ["save_printer_selection_route",
                {"document_printer": "DocPrinter", "label_printer": "LabelPrinter"},
                {
                    "message": "打印机选择已保存",
                    "document_printer": "DocPrinter",
                    "label_printer": "LabelPrinter",
                    "document": ["DocPrinter"],
                    "label": ["LabelPrinter"]
                }];
        "workflow_label_dispatch" =>
            ["workflow_label_dispatch_route",
                {"model_number": "M-1", "quantity": 2, "idempotency_key": "idem-1"},
                {
                    "message": "标签已打印",
                    "model_number": "M-1",
                    "product_name": "M-1",
                    "quantity": 2,
                    "status": "printed"
                }];
    );
    tool!("business_event",
        "shipment_create" =>
            ["submit_business_shipment_create_event",
                {
                    "unit_name": "ACME Trading",
                    "items": [{"sku": "sku-1", "qty": 2}],
                    "contact_person": "Lee",
                    "contact_phone": "13800000000"
                },
                {"event": "shipment.created", "published": true}];
    );
    tool!("system_maintenance",
        "set_default_printer" =>
            ["set_default_printer",
                {"printer_name": "HP"},
                {"message": "默认打印机已更新", "http_status_code": 200}];
        "enable_startup" =>
            ["enable_startup", {}, {"message": "已启用开机启动", "http_status_code": 200}];
        "disable_startup" =>
            ["disable_startup", {}, {"message": "已关闭开机启动", "http_status_code": 200}];
        "backup_database" =>
            ["backup_database",
                {},
                {"message": "数据库备份完成", "backup_file": "backup.sql", "http_status_code": 200}];
        "delete_database_backup" =>
            ["delete_database_backup",
                backup,
                {"message": "备份已删除", "backup_file": "backup.sql", "http_status_code": 200}];
        "restore_database" =>
            ["restore_database",
                backup,
                {"message": "数据库恢复完成", "backup_file": "backup.sql", "http_status_code": 200}];
        "clear_performance_cache" =>
            ["clear_performance_cache",
                {"pattern": "test:*"},
                {"message": "已清除模式 'test:*' 的缓存 (5 个键)", "http_status_code": 200}];
        "invalidate_performance_cache" =>
            ["invalidate_performance_cache",
                {"keys": ["k1"]},
                {
                    "message": "已删除 1 个缓存键",
                    "data": {"deleted_count": 1, "requested_keys": 1},
                    "http_status_code": 200
                }];
        "reinitialize_performance" =>
            ["reinitialize_performance",
                {},
                {"message": "性能优化系统已重新初始化", "data": {"status": "ok"}, "http_status_code": 200}];
    );
    tool!("excel_analyzer",
        "analyze" =>
            ["analyze_excel_template_zones",
                template,
                {
                    "file_path": "/tmp/template.xlsx",
                    "file": "template.xlsx",
                    "sheet": "Sheet1",
                    "structure": {"max_row": 8, "max_col": 4},
                    "zones": [{"name": "header", "type": "template"}],
                    "merged_cells": [],
                    "editable_ranges": [],
                    "cells": {}
                }];
    );
    tool!("excel_toolkit",
        "view" =>
            ["view_excel_content",
                {"file_path": "/tmp/template.xlsx", "sheet_name": "Sheet1", "max_rows": 20},
                {
                    "file_path": "/tmp/template.xlsx",
                    "file": "template.xlsx",
                    "sheet": "Sheet1",
                    "structure": {"max_row": 2, "max_col": 2, "dimensions": "A1:B2"},
                    "content": [{"row": 1, "cells": [{"coordinate": "A1", "value": "客户"}]}],
                    "row_count": 1
                }];
        "merged" =>
            ["inspect_excel_merged_cells",
                template,
                {
                    "file_path": "/tmp/template.xlsx",
                    "file": "template.xlsx",
                    "sheet": "Sheet1",
                    "merged_cells": [],
                    "count": 0
                }];
        "styles" =>
            ["inspect_excel_cell_styles",
                {"file_path": "/tmp/template.xlsx", "sheet_name": "Sheet1", "max_rows": 10},
                {
                    "file_path": "/tmp/template.xlsx",
                    "file": "template.xlsx",
                    "sheet": "Sheet1",
                    "styles": [{"coordinate": "A1", "value": "客户"}]
                }];
        "structure" =>
            ["inspect_excel_structure",
                template,
                {
                    "file_path": "/tmp/template.xlsx",
                    "file": "template.xlsx",
                    "sheet_names": ["Sheet1"],
                    "current_sheet": "Sheet1",
                    "structure": {"total_rows": 2, "total_columns": 2},
                    "columns": [{"index": 1, "letter": "A", "header": "客户"}]
                }];
    );
    tool!("label_template_generator",
        "execute" =>
            ["generate_label_template_from_image",
                {
                    "image_path": "/tmp/label.png",
                    "class_name": "ProductLabelTemplate",
                    "enable_ocr": true
                },
                {
                    "image_path": "/tmp/label.png",
                    "analysis": {"file": "label.png", "size": [800, 600]},
                    "ocr_result": {"success": true, "fields": [{"label": "品名", "value": "清漆"}]},
                    "code": "class ProductLabelTemplate:\\n    pass\\n"
                }];
    );
    tool!("document_template",
        "create" =>
            ["create_document_template",
                {
                    "name": "发货模板",
                    "template_type": "Excel",
                    "fields": [{"label": "客户"}],
                    "preview_data": {"sheet_name": "Sheet1"}
                },
                {
                    "message": "模板创建成功",
                    "template": {"id": "db:1", "db_id": 1, "name": "发货模板"},
                    "http_status_code": 200
                }];
        "update" =>
            ["update_document_template",
                {"id": "db:1", "name": "发货模板 v2", "fields": [{"label": "客户"}]},
                {
                    "message": "模板更新成功",
                    "template": {"id": "db:1", "db_id": 1, "name": "发货模板 v2"},
                    "http_status_code": 200
                }];
        "delete" =>
            ["delete_document_template",
                {"id": "db:1"},
                {"message": "模板删除成功", "deleted": {"id": "db:1", "db_id": 1}, "http_status_code": 200}];
    );
    tool!("generate_office_document",
        "execute" =>
            ["generate_contract_docx",
                {"user_request": "Generate a contract", "output_format": "docx"},
                {
                    "message": "document generated",
                    "file_name": "contract.docx",
                    "download_url": "/api/ai/kitten/document/pickup/token",
                    "pickup_token": "token",
                    "artifacts": [
                        {
                            "artifact_type": "office_document",
                            "name": "contract.docx",
                            "source": "generate_office_document"
                        }
                    ]
                }],
            ["generate_from_template",
                {
                    "template_id": "db:1",
                    "file_path": "@uploads/明细.xlsx",
                    "sheet_name": "明细",
                    "output_name": "生产打印单.xlsx"
                },
                {
                    "message": "已按模板《生产打印单》写入 10 行真实数据。",
                    "file_name": "生产打印单.xlsx",
                    "download_url": "/api/ai/kitten/document/pickup/token",
                    "pickup_token": "token",
                    "artifacts": [
                        {
                            "artifact_type": "office_document",
                            "name": "生产打印单.xlsx",
                            "source": "generate_office_document"
                        }
                    ]
                }];
    );
    tool!("excel_vector_index",
        "execute" =>
            ["build_excel_vector_index",
                {"file_path": "/tmp/products.xlsx", "index_name": "products"},
                {
                    "message": "index built",
                    "index_id": "excel-index-1",
                    "excel_vector_index_id": "excel-index-1",
                    "excel_index_id": "excel-index-1",
                    "chunk_count": 3,
                    "row_count": 10
                }];
        "query" =>
            ["query_excel_vector_index",
                {"index_id": "excel-index-1", "query": "5003 清漆", "top_k": 3},
                {
                    "index_id": "excel-index-1",
                    "query": "5003 清漆",
                    "hits": [{"score": 0.92, "row": {"model_number": "5003", "product_name": "清漆"}}]
                }];
    );
    tool!("ocr",
        "recognize" =>
            ["recognize_ocr_image",
                {"file_path": "/tmp/label.png"},
                {
                    "message": "识别成功",
                    "text": "购货单位：ACME Trading",
                    "file_path": "/tmp/label.png",
                    "artifacts": [{"artifact_type": "ocr_text", "name": "ocr_result"}]
                }];
        "request" =>
            ["publish_business_ocr_request",
                {
                    "request_id": "ocr-request-1",
                    "image_url": "https://example.invalid/label.png",
                    "ocr_type": "general"
                },
                {
                    "success": false,
                    "execution_state": "pending",
                    "retryable": false,
                    "message": "OCR 请求已发布",
                    "request_id": "ocr-request-1",
                    "image_url": "https://example.invalid/label.png",
                    "ocr_type": "general",
                    "user_id": "tenant-a",
                    "event": "ocr.requested",
                    "published": true
                }];
        "extract" =>
            ["extract_ocr_fields",
                {"text": "购货单位：ACME Trading\n联系人：Alice"},
                {
                    "message": "提取成功",
                    "data": {"purchase_unit": "ACME Trading", "contact_person": "Alice"}
                }];
        "analyze" =>
            ["analyze_ocr_text",
                {"text": "订单编号：SO-1\n购货单位：ACME Trading"},
                {"message": "分析成功", "data": {"text_type": "order", "confidence": 0.67}}];
        "recognize_and_extract" =>
            ["recognize_and_extract_ocr_image",
                {"file_path": "/tmp/order.png"},
                {
                    "message": "识别和提取成功",
                    "text": "购货单位：ACME Trading",
                    "data": {"purchase_unit": "ACME Trading"},
                    "analysis": {"text_type": "customer", "confidence": 0.67},
                    "artifacts": [{"artifact_type": "ocr_text", "name": "ocr_result"}]
                }];
    );
    tool!("dataset_rag",
        "query" =>
            ["query_dataset_rag_with_citations",
                {
                    "dataset_id": "platform-docs",
                    "query": "Which model should AI routes use?",
                    "top_k": 2,
                    "include_answer": true
                },
                {
                    "dataset_id": "platform-docs",
                    "query": "Which model should AI routes use?",
                    "answer": "AI routes should use XCauto [1].",
                    "chunks": [
                        {
                            "chunk_id": "chunk_1",
                            "text": "AI routes should use XCauto.",
                            "source": "policy.pdf"
                        }
                    ],
                    "citations": [{"index": 1, "source": "policy.pdf", "chunk_index": 0}]
                }];
        "ingest_document" =>
            ["ingest_dataset_document",
                {
                    "dataset_id": "platform-docs",
                    "source": "policy.pdf",
                    "text": "AI routes should use XCauto.",
                    "tenant_id": "tenant-a",
                    "metadata": {"doc_type": "policy"}
                },
                {
                    "dataset_id": "platform-docs",
                    "document": {"document_id": "doc_1", "source": "policy.pdf"},
                    "chunk_count": 1
                }];
        "diff_versions" =>
            ["diff_dataset_document_versions",
                {
                    "dataset_id": "platform-docs",
                    "source": "policy.pdf",
                    "from_version": "v1",
                    "to_version": "latest"
                },
                {
                    "dataset_id": "platform-docs",
                    "source": "policy.pdf",
                    "from_version": 1,
                    "to_version": 2,
                    "changed": true,
                    "added_lines": ["Use AgentOrchestrator."],
                    "removed_lines": [],
                    "diff": ["--- policy.pdf@v1", "+++ policy.pdf@v2"]
                }];
        "rollback_version" =>
            ["rollback_dataset_document_version",
                {
                    "dataset_id": "platform-docs",
                    "source": "policy.pdf",
                    "target_version": "v1",
                    "metadata": {"reason": "bad update"}
                },
                {
                    "dataset_id": "platform-docs",
                    "document": {"document_id": "doc_rollback", "source": "policy.pdf"},
                    "chunk_count": 1,
                    "rolled_back_from": {"document_id": "doc_v1", "version": 1}
                }];
        "rebuild_index" =>
            ["rebuild_dataset_index",
                {
                    "dataset_id": "platform-docs",
                    "tenant_id": "tenant-a",
                    "background": true,
                    "max_attempts": 1
                },
                {
                    "dataset_id": "platform-docs",
                    "job": {"job_id": "rag_rebuild_1", "status": "queued"},
                    "background": true
                }];
        "cancel_rebuild" =>
            ["cancel_dataset_rebuild",
                {"dataset_id": "platform-docs", "job_id": "rag_rebuild_1"},
                {
                    "dataset_id": "platform-docs",
                    "job_id": "rag_rebuild_1",
                    "job": {"job_id": "rag_rebuild_1", "status": "cancelled"}
                }];
        "delete_document" =>
            ["delete_dataset_document",
                {"dataset_id": "platform-docs", "document_id": "doc_1"},
                {"dataset_id": "platform-docs", "document_id": "doc_1", "deleted_chunks": 1}];
        "update_document_acl" =>
            ["update_dataset_document_acl",
                {
                    "dataset_id": "platform-docs",
                    "document_id": "doc_1",
                    "acl": {"allow_actors": ["user-a"], "deny_actors": []}
                },
                {
                    "dataset_id": "platform-docs",
                    "document_id": "doc_1",
                    "acl": {"allow_actors": ["user-a"]}
                }];
        "clear_dataset" =>
            ["clear_dataset_documents",
                {"dataset_id": "persy-knowledge"},
                {"dataset_id": "persy-knowledge", "deleted_documents": 2, "deleted_chunks": 8}];
    );
    tool!("memory_v2",
        "propose_candidate" =>
            ["propose_memory_v2_candidate",
                {
                    "memory_type": "preference",
                    "key": "favorite_customer",
                    "value": "ACME Trading",
                    "source": "settings_ui",
                    "confidence": 0.9
                },
                {
                    "created": true,
                    "candidate": {
                        "memory_id": "mem_1",
                        "memory_type": "preference",
                        "key": "favorite_customer",
                        "status": "pending"
                    }
                }];
        "confirm" =>
            ["confirm_memory_v2_candidate",
                {"memory_id": "mem_1"},
                {"memory": {"memory_id": "mem_1", "status": "active", "eligible_for_planner": true}}];
        "reject" =>
            ["reject_memory_v2_candidate",
                {"memory_id": "mem_1", "reason": "not useful"},
                {"memory": {"memory_id": "mem_1", "status": "rejected"}}];
        "correct" =>
            ["correct_memory_v2_record",
                {
                    "memory_id": "mem_1",
                    "key": "favorite_customer",
                    "value": "ACME Trading Ltd.",
                    "reason": "user corrected value"
                },
                {
                    "memory": {
                        "memory_id": "mem_1",
                        "key": "favorite_customer",
                        "value": "ACME Trading Ltd."
                    }
                }];
        "delete" =>
            ["delete_memory_v2_record",
                {"memory_id": "mem_1", "reason": "user removed memory"},
                {"memory": {"memory_id": "mem_1", "status": "deleted"}}];
    );

    let source = "a".repeat(64);
    let binding = "b".repeat(64);
    let table = format!("table:{binding}");
    let mut coordinates = json!({
        "file_path": "owned-document.docx", "table_id": table, "expected_sha256": source,
        "row_range": [2, 100], "native_columns": [2], "column_types": {"c2": "number"}
    });
    let mut aggregate = coordinates.clone();
    aggregate["metrics"] = json!([{"column": "c2", "op": "sum"}]);
    let statistics = coordinates.clone();
    coordinates["query_expression"] = json!("c2 >= 0");
    tool!("excel_analysis",
        "read" =>
            ["workbook_typed_native_value_lookup_contract", {
                "file_path": "sample.xlsx", "view": "cells", "sheet_name": "Sheet1",
                "value_match": {"value_type": "boolean", "value_state": "present", "value": false},
                "expected_sha256": source, "max_rows": 1
            }, {"data": {
                "view": "cells", "sheet_name": "Sheet1", "source_sha256": source,
                "lookup_binding": binding, "total_items": 1,
                "cells": [{"address": "A2", "value_type": "boolean", "value_state": "present", "value": false}],
                "has_more": false, "next_offset": null, "next_cursor": null
            }}],
            ["workbook_native_cells_page_contract", {
                "file_path": "sample.xlsx", "view": "cells", "sheet_name": "Sheet1",
                "offset": 1, "max_rows": 1, "expected_sha256": source
            }, {"data": {
                "view": "cells", "sheet_name": "Sheet1", "source_sha256": source, "offset": 1,
                "cells": [{"address": "A2", "value": 7}], "has_more": false, "next_offset": null
            }}],
            ["document_native_table_cell_readback_contract", {
                "file_path": "owned-document.docx", "view": "cells", "table_id": table,
                "expected_sha256": source, "max_rows": 1
            }, {"data": {
                "view": "cells", "source_sha256": source, "source_status": "complete",
                "items": [{"cell_id": format!("cell:{}", "c".repeat(64)), "value": "0"}],
                "has_more": false, "next_offset": null, "next_cursor": null
            }}];
    );
    let exports = ["xlsx", "csv"].map(|ext| {
        sample(
            &format!("workbook_export_{ext}_contract"),
            json!({"file_path": format!("result.{ext}"), "rows": [{"name": "item", "quantity": 1}]}),
            json!({"data": {"file_path": format!("/workspace/result.{ext}"),
                             "row_count": 1, "columns": ["name", "quantity"]}}),
        )
    });
    rows.push(("excel_analysis", "export", exports.into()));
    tool!("excel_analysis",
        "aggregate" =>
            ["workbook_aggregate_contract", {"file_path": "sample.xlsx", "metrics": [{"column": "amount", "op": "sum"}]}, {}],
            ["native_table_aggregate_contract", aggregate, {}];
        "query" => ["native_table_coordinate_query_contract", coordinates, {"data": {"items": [], "known_total": 0}}];
        "statistics" =>
            ["workbook_statistics_contract", {"file_path": "sample.xlsx", "expected_row_count": 1}, {"row_count": 1, "data": {}}],
            ["native_table_statistics_contract", statistics, {"row_count": 99, "data": {}}];
    );
    tool!("excel_join_compare",
        "join" => ["workbook_join_contract", {"file_paths": ["left.xlsx", "right.xlsx"], "join_keys": ["id"]},
                   {"action": "join", "row_count": 1}];
        "diff" => ["workbook_diff_contract", {"file_path_a": "left.xlsx", "file_path_b": "right.xlsx", "key_columns": ["id"]},
                   {"action": "diff", "rows_with_value_changes": {"count": 1}}];
    );
    tool!("aiopen",
        "api_catalog" => ["list_aiopen_catalog", {}, {"routes":[{"path":"/api/ai/chat","enabled":true}]}];
        "chat" => ["invoke_aiopen_chat", {"message":"你好","request_id":"contract-aiopen-chat"}, {"data":{"reply":"你好"}}];
        "ui_upload" => ["upload_text_file", {"selector":"input[type=file]",
           "files":[{"name":"sample.txt","text":"AIOPEN upload sample","type":"text/plain"}]}, {"uploaded":["sample.txt"]}];
    );
    rows
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn contract_samples() -> String {
    serde_json::to_string(&catalog()).expect("contract samples contain only JSON values")
}

#[test]
fn ordered_examples_keep_their_identity_and_outcomes() {
    let mut identities = std::collections::HashMap::new();
    for (tool, action, cases) in catalog() {
        assert!(!cases.is_empty());
        for case in &cases {
            let keys = case.as_object().unwrap().keys().map(String::as_str);
            assert!(keys.eq(["name", "input", "output"]));
        }
        assert!(identities.insert((tool, action), cases).is_none());
    }
    let documents = &identities[&("generate_office_document", "execute")];
    assert_eq!(documents[0]["name"], "generate_contract_docx");
    assert_eq!(documents[1]["name"], "generate_from_template");
    assert_eq!(
        identities[&("ocr", "request")][0]["output"]["success"],
        false
    );
}
