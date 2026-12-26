//! Ordered tool inputs. The host overlays imported business and runtime contracts.
use crate::schema::object;
use serde_json::{json, Value};

fn closed(mut schema: Value) -> Value {
    schema["additionalProperties"] = json!(false);
    schema
}

fn reports() -> Value {
    fn merge(mut fields: Value, more: Value) -> Value {
        if let (Value::Object(lhs), Value::Object(rhs)) = (&mut fields, more) {
            lhs.extend(rhs);
        }
        fields
    }
    let period = json!({"type": "string", "enum": ["this_month"],
        "description": "用户要求本月或这个月时传 this_month，由宿主计算完整自然月，勿同时传日期"});
    let dates = |kind: Value| {
        json!({
            "start_date": {"type": kind, "description": "开始日期 YYYY-MM-DD"},
            "end_date": {"type": kind, "description": "结束日期 YYYY-MM-DD，包含当天"}
        })
    };
    let sales = |extra: Value| {
        let common = merge(
            dates(json!("string")),
            json!({
                "customer_id": {"type": "integer"}, "customer_name": {"type": "string", "description": "客户完整名称"},
                "status": {"type": "string", "description": "订单状态，已确认用 confirmed"},
                "payment_state": {"type": "string"}, "min_amount_exclusive": {"type": "number"}, "region": {"type": "string"}
            }),
        );
        json!({"type": "object", "additionalProperties": false, "properties": merge(common, extra)})
    };
    let ledger = merge(
        dates(json!(["string", "null"])),
        json!({
            "period": period, "account_id": {"type": ["integer", "string", "null"]},
            "account_code": {"type": ["string", "null"]}, "status": {"type": ["string", "null"]},
            "page": {"type": "integer"}, "per_page": {"type": "integer"}
        }),
    );
    json!([
        ["excel_analysis", "statistics", object(&["file_path"], json!({
            "file_path": "string", "sheet_name": "string", "expected_row_count": "integer",
            "expected_totals": {"type": "object", "additionalProperties": {"type": "number"}}
        }))],
        ["sales", "execute_closed_loop", object(&["payload"], json!({
            "payload": {"type": "object", "description": "销售闭环包含 order、fulfillment、invoice、payment_allocation。部分交付按 order.items 顺序在 fulfillment.line_quantities 提供各行正数交付量，fulfillment.quantity 为交付总量，invoice 和 payment_allocation 的 requested 均为 false。整单交付并开票时，payment_allocation.amount 仅填写明确的实收金额，可低于开票总额。"}
        }))],
        ["sales", "query", sales(json!({"keyword": {"type": "string"}, "search": {"type": "string"},
            "page": {"type": "integer"}, "per_page": {"type": "integer"}}))],
        ["reports", "sales_summary", sales(json!({"period": period, "group_by": {"type": "string"}}))],
        ["finance", "ledger_query", {"type": "object", "properties": ledger}],
        ["reports", "export", sales(json!({
            "report_type": {"type": "string", "enum": ["sales", "inventory", "purchase"]},
            "group_by": {"type": "string"}, "filename": {"type": "string"},
            "order_no": {"type": "string", "description": "只导出这一张销售订单"},
            "data": {"type": "array"}, "warehouse_id": {"type": "integer"},
            "category": {"type": "string"}, "model_number": {"type": "string"}
        }))]
    ])
}

pub fn catalog() -> Value {
    let shipment_products = json!({
        "type": "array",
        "minItems": 1,
        "items": {
            "type": "object",
            "required": ["unit_price"],
            "allOf": [
                {
                    "anyOf": [{"required": ["product_name"]}, {"required": ["name"]}]
                },
                {
                    "anyOf": [
                        {"required": ["quantity_kg"]},
                        {
                            "required": ["quantity", "unit"],
                            "properties": {
                                "unit": {
                                    "pattern": "^(?:[kK][gG]|公斤|千克)$",
                                    "type": "string"
                                }
                            }
                        },
                        {
                            "required": ["quantity", "quantity_unit"],
                            "properties": {
                                "quantity_unit": {
                                    "pattern": "^(?:[kK][gG]|公斤|千克)$",
                                    "type": "string"
                                }
                            }
                        },
                        {
                            "allOf": [
                                {
                                    "anyOf": [
                                        {"required": ["quantity_tins"]},
                                        {"required": ["quantity", "unit"]},
                                        {
                                            "required": ["quantity", "quantity_unit"]
                                        }
                                    ]
                                },
                                {
                                    "anyOf": [
                                        {"required": ["tin_spec"]},
                                        {"required": ["spec_per_tin"]},
                                        {"required": ["spec"]},
                                        {"required": ["weight_per_unit"]}
                                    ]
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    });
    let file_paths = json!({
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": 50,
        "description": "逐项列出本轮指定的文件名或上传 ID（最多 50 个）"
    });
    let revision = json!({
        "type": "string",
        "pattern": "^[0-9a-f]{64}$",
        "description": "引用已有预演执行时必须提供用户核对的精确版本；请先读取 elt_import.preview"
    });
    let request_id = json!({"type": "string", "minLength": 1, "maxLength": 128});
    let shared = json!({
        "products_delete": object(&["id"], json!({"id": "integer"})),
        "print_test": object(&["printer_name"], json!({"printer_name": "string"})),
        "database_backup": object(&["backup_file"], json!({"backup_file": "string"})),
        "excel_toolkit_view": object(&["file_path"], json!({
            "file_path": "string", "sheet_name": "string", "max_rows": "integer"
        })),
        "excel_toolkit_merged": object(&["file_path"], json!({"file_path": "string", "sheet_name": "string"})),
        "document_template_ingest": object(&[], json!({
            "file_path": "string", "original_file_path": "string", "filename": "string",
            "template_name": "string", "name": "string", "template_scope": "string",
            "business_scope": "string", "source": "string"
        })),
        "sales_quote": {
            "type": "object",
            "required": ["items"],
            "anyOf": [{"required": ["customer_id"]}, {"required": ["customer_name"]}],
            "properties": {
                "customer_id": {"type": "integer", "title": "客户编号"},
                "customer_name": {"type": "string", "title": "客户名称"},
                "items": {
                    "type": "array",
                    "title": "报价明细",
                    "items": object(&["quantity", "unit_price"], json!({
                        "product_id": "integer", "model_number": "string",
                        "quantity": "number", "unit_price": "number"
                    }))
                }
            }
        },
        "memory_v2_reject": closed(object(&["memory_id"], json!({"memory_id": "string", "reason": "string"}))),
        "ocr_recognize": object(&["file_path"], json!({"file_path": "string"})),
        "ocr_extract": object(&["text"], json!({"text": "string"})),
    });

    let history = json!([
        ["conversation_history", "read", {
            "type": "object",
            "additionalProperties": false,
            "properties": {
                "before_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "读取该原始消息编号之前的消息，与after_id/message_id互斥"
                },
                "after_id": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "读取该原始消息编号之后的消息，与before_id/message_id互斥"
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "消息数量上限，默认10"
                },
                "message_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "精确读取当前会话内的SQL消息编号"
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "单条消息正文字符偏移，默认0；使用上次next_offset继续"
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 12000,
                    "description": "单次返回正文总字符预算，默认6000；非全文片段会注明total_chars/next_offset"
                }
            }
        }],
    ]);

    let business = json!([
        ["business_db", "write", object(&["entity", "operation", "payload"], json!({
            "entity": {
                "type": "string",
                "enum": ["customers", "products", "materials", "shipment_records"]
            },
            "operation": {
                "type": "string",
                "enum": [
                    "create",
                    "ensure_exists",
                    "upsert",
                    "update",
                    "delete",
                    "batch_delete"
                ]
            },
            "payload": "object"
        }))],

        ["customers", "create", object(&["unit_name"], json!({
            "unit_name": "string", "customer_name": "string", "name": "string",
            "contact_person": "string", "contact_phone": "string",
            "contact_address": "string", "address": "string"
        }))],
        ["customers", "update", object(&["id"], json!({
            "id": "integer", "customer_id": "integer", "unit_name": "string",
            "customer_name": "string", "name": "string", "contact_person": "string",
            "contact_phone": "string", "contact_address": "string", "address": "string",
            "expected_version": "integer"
        }))],
        ["customers", "delete", object(&["id"], json!({
            "id": "integer", "customer_id": "integer",
            "force": {
                "type": "boolean",
                "description": "级联删除关联产品和发货记录，须有效登录及跨域编辑权限；不是仅忽略关联检查"
            }
        }))],
        ["customers", "batch_delete", object(&["ids"], json!({
            "ids": "array", "customer_ids": "array",
            "force": {
                "type": "boolean",
                "description": "级联删除关联产品和发货记录，须有效登录及跨域编辑权限；不是仅忽略关联检查"
            }
        }))],
        ["customers", "clear", object(&[], json!({}))],

        ["products", "create", object(&["name_or_model"], json!({
            "name_or_model": "string", "unit_name": "string", "product_name": "string",
            "name": "string", "model_number": "string", "product_code": "string",
            "specification": "string", "unit_price": "number", "price": "number",
            "unit": "string"
        }))],
        ["products", "update", object(&["id"], json!({
            "id": "integer", "product_name": "string", "name": "string",
            "model_number": "string", "product_code": "string", "specification": "string",
            "unit_price": "number", "price": "number", "unit": "string",
            "quantity": "number"
        }))],
        ["products", "delete", "products_delete"],
        ["products", "batch_create", object(&["products"], json!({"products": "array"}))],
        ["products", "batch_delete", object(&["ids"], json!({"ids": "array", "product_ids": "array"}))],
        ["products", "clear", object(&[], json!({}))],

        ["materials", "create", object(&["name"], json!({
            "name": "string", "material_name": "string", "material_code": "string",
            "category": "string", "unit": "string", "quantity": "number",
            "min_stock": "number", "min_quantity": "number"
        }))],
        ["materials", "update", object(&["id"], json!({
            "id": "integer", "name": "string", "category": "string", "unit": "string",
            "quantity": "number", "min_stock": "number"
        }))],
        ["materials", "delete", "products_delete"],
        ["materials", "batch_delete", object(&[], json!({"ids": "array", "material_ids": "array"}))],
        ["materials", "clear", object(&[], json!({}))],

        ["inventory", "create_storage_location", object(&[], json!({
            "warehouse_id": {}, "code": "string", "name": "string", "status": "string"
        }))],
        ["inventory", "update_storage_location", object(&["location_id"], json!({
            "location_id": "integer", "warehouse_id": {}, "code": "string",
            "name": "string", "status": "string"
        }))],
        ["inventory", "create_warehouse", object(&[], json!({"code": "string", "name": "string", "status": "string"}))],
        ["inventory", "update_warehouse", object(&["warehouse_id"], json!({
            "warehouse_id": "integer", "code": "string", "name": "string",
            "status": "string"
        }))],
        ["inventory", "delete_warehouse", object(&["warehouse_id"], json!({"warehouse_id": "integer"}))],
        ["inventory", "stock_in", {
            "type": "object",
            "required": ["quantity"],
            "allOf": [
                {
                    "anyOf": [
                        {"required": ["product_id"]},
                        {"required": ["model_number"]}
                    ]
                },
                {
                    "anyOf": [
                        {"required": ["warehouse_id"]},
                        {"required": ["warehouse_name"]}
                    ]
                }
            ],
            "properties": {
                "model_number": {"type": "string", "title": "产品型号"},
                "warehouse_name": {"type": "string", "title": "入库仓库名称"},
                "product_id": {},
                "warehouse_id": {},
                "quantity": {"type": "number"},
                "batch_no": {"type": "string"},
                "location_id": {},
                "unit_price": {"type": "number"},
                "reference_type": {"type": "string"},
                "reference_id": {},
                "operator": {"type": "string"},
                "remark": {"type": "string"}
            }
        }],
        ["inventory", "stock_out", object(&["product_id", "warehouse_id", "quantity"], json!({
            "product_id": {"not": {"type": "null"}},
            "warehouse_id": {"not": {"type": "null"}}, "quantity": "number",
            "batch_no": "string", "location_id": {}, "unit_price": "number",
            "reference_type": "string", "reference_id": {}, "operator": "string",
            "remark": "string"
        }))],
        ["inventory", "transfer", object(&["product_id", "from_warehouse_id", "to_warehouse_id", "quantity"], json!({
            "product_id": {"not": {"type": "null"}},
            "from_warehouse_id": {"not": {"type": "null"}},
            "to_warehouse_id": {"not": {"type": "null"}}, "quantity": "number",
            "batch_no": "string", "from_location_id": {}, "to_location_id": {},
            "operator": "string", "remark": "string"
        }))],

        ["purchase", "create_supplier", object(&[], json!({
            "name": "string", "contact_person": "string", "contact_phone": "string",
            "address": "string", "status": "string"
        }))],
        ["purchase", "update_supplier", object(&["supplier_id"], json!({
            "supplier_id": "integer", "name": "string", "contact_person": "string",
            "contact_phone": "string", "address": "string", "status": "string"
        }))],
        ["purchase", "delete_supplier", object(&["supplier_id"], json!({"supplier_id": "integer"}))],
        ["purchase", "create_order", object(&[], json!({
            "supplier_id": {}, "items": "array", "order_date": "string",
            "expected_date": "string", "remark": "string"
        }))],
        ["purchase", "update_order", object(&["order_id"], json!({
            "order_id": "integer", "supplier_id": {}, "items": "array", "status": "string",
            "remark": "string"
        }))],
        ["purchase", "approve_order", object(&["order_id"], json!({"order_id": "integer", "approver": "string"}))],
        ["purchase", "cancel_order", object(&["order_id"], json!({"order_id": "integer"}))],
        ["purchase", "create_inbound", object(&[], json!({
            "supplier_id": {}, "order_id": {}, "items": "array", "inbound_date": "string",
            "operator": "string", "remark": "string"
        }))],
        ["purchase", "post_return", object(&["return_no", "inbound_id", "approval_request_id", "items"], json!({
            "return_no": {"type": "string", "minLength": 1, "maxLength": 50},
            "inbound_id": {"type": "integer", "minimum": 1},
            "approval_request_id": {"type": "integer", "minimum": 1},
            "items": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["inbound_item_id", "quantity"],
                    "additionalProperties": false,
                    "properties": {
                        "inbound_item_id": {"type": "integer", "minimum": 1},
                        "quantity": {"type": ["string", "number"]}
                    }
                }
            }
        }))],

        ["finance", "create_transaction", object(&["transaction_type", "amount"], json!({
            "transaction_type": {
                "type": "string",
                "enum": [
                    "revenue",
                    "expense",
                    "receivable",
                    "payable",
                    "receipt",
                    "payment",
                    "adjustment"
                ]
            },
            "amount": "number", "currency": "string", "description": "string",
            "reference_type": "string", "reference_id": "string",
            "transaction_date": "string", "due_date": "string", "status": "string",
            "counterparty_name": "string", "counterparty_id": {}, "created_by": "string"
        }))],
        ["finance", "update_transaction", object(&["transaction_id"], json!({
            "transaction_id": "integer", "amount": "number", "currency": "string",
            "description": "string", "reference_type": "string", "reference_id": "string",
            "transaction_date": "string", "due_date": "string", "status": "string",
            "counterparty_name": "string", "counterparty_id": {}
        }))],
        ["finance", "delete_transaction", object(&["transaction_id"], json!({"transaction_id": "integer"}))],
    ]);

    let operations = json!([
        ["employee", "context", object(&["task"], json!({
            "employee_id": "string", "pack_id": "string", "task": "string",
            "input": "object"
        }))],

        ["business_event", "print_label", object(&["document_name"], json!({
            "job_id": "string", "document_name": "string", "printer_id": "string",
            "copies": "integer"
        }))],
        ["business_event", "inventory_update", object(&["product_id"], json!({
            "product_id": "string", "warehouse_id": "string", "delta": "integer",
            "reason": "string", "new_quantity": "integer"
        }))],
        ["business_event", "shipment_create", object(&["unit_name"], json!({
            "unit_name": "string", "items": "array", "contact_person": "string",
            "contact_phone": "string"
        }))],

        ["shipment_records", "create", {
            "type": "object",
            "required": [],
            "allOf": [
                {
                    "anyOf": [
                        {"required": ["unit_name"]},
                        {"required": ["purchase_unit"]}
                    ]
                },
                {"anyOf": [{"required": ["products"]}, {"required": ["items"]}]}
            ],
            "properties": {
                "unit_name": {"type": "string"},
                "purchase_unit": {"type": "string"},
                "products": shipment_products,
                "items": shipment_products,
                "contact_person": {"type": "string"},
                "contact_phone": {"type": "string"}
            }
        }],
        ["shipment_records", "update", object(&["id"], json!({
            "id": "integer", "unit_name": "string", "purchase_unit": "string",
            "products": "array", "items": "array", "date": "string", "status": "string"
        }))],
        ["shipment_records", "delete", "products_delete"],
        ["shipment_records", "clear", object(&[], json!({}))],

        ["shipment_orders", "generate", object(&["unit_name", "products"], json!({
            "unit_name": "string", "purchase_unit": "string",
            "products": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "product_name": {"type": "string"},
                        "model_number": {"type": "string"},
                        "quantity_tins": {"type": "number"},
                        "tin_spec": {"type": "number"},
                        "spec_per_tin": {"type": "number"},
                        "spec": {"type": "number"},
                        "weight_per_unit": {"type": "number"},
                        "quantity_kg": {"type": "number"},
                        "quantity": {"type": "number"},
                        "unit": {"type": "string"},
                        "quantity_unit": {"type": "string"},
                        "unit_price": {"type": "number"}
                    }
                }
            },
            "items": "array", "date": "string"
        }))],
        ["shipment_orders", "generate_batch", object(&["shipments"], json!({"shipments": "array"}))],
        ["shipment_orders", "print", object(&["file_path"], json!({
            "file_path": "string", "order_id": {}, "printer_name": "string"
        }))],
        ["shipment_orders", "clear_shipment", object(&["purchase_unit"], json!({"purchase_unit": "string", "unit_name": "string"}))],
        ["shipment_orders", "set_sequence", object(&["sequence"], json!({"sequence": "integer"}))],
        ["shipment_orders", "reset_sequence", {"type": "object", "properties": {}}],
        ["shipment_orders", "clear_all", {"type": "object", "properties": {}}],
        ["shipment_orders", "delete", object(&["id"], json!({
            "id": "integer", "shipment_id": "integer", "order_id": "integer",
            "order_number": "string"
        }))],

        ["print", "print_document", object(&["file_path"], json!({
            "file_path": "string", "printer_name": "string", "use_automation": "boolean"
        }))],
        ["print", "print_label", object(&["file_path"], json!({
            "file_path": "string", "printer_name": "string", "copies": "integer"
        }))],
        ["print", "test", "print_test"],
        ["print", "save_printer_selection", {
            "type": "object",
            "properties": {
                "document_printer": {"type": "string"},
                "label_printer": {"type": "string"}
            }
        }],
        ["print", "workflow_label_dispatch", object(&["model_number"], json!({
            "model_number": "string", "quantity": "integer", "idempotency_key": "string"
        }))],

        ["system_maintenance", "set_default_printer", "print_test"],
        ["system_maintenance", "enable_startup", object(&[], json!({}))],
        ["system_maintenance", "disable_startup", object(&[], json!({}))],
        ["system_maintenance", "backup_database", object(&[], json!({}))],
        ["system_maintenance", "delete_database_backup", "database_backup"],
        ["system_maintenance", "restore_database", "database_backup"],
        ["system_maintenance", "clear_performance_cache", object(&[], json!({"pattern": "string"}))],
        ["system_maintenance", "invalidate_performance_cache", object(&["keys"], json!({"keys": {"type": "array", "minItems": 1}}))],
        ["system_maintenance", "reinitialize_performance", object(&[], json!({}))],
    ]);

    let documents = json!([
        ["elt_import", "preview", object(&[], json!({
            "run_id": {"type": "string", "description": "只读查看已有预演或回执；不会新建或执行导入"},
            "file_path": {"type": "string", "description": "已上传的单个文件名或上传记录 ID（不是本地目录路径）"},
            "file_paths": file_paths, "valid_rows_only": "boolean",
            "accept_suggested": {
                "type": "boolean",
                "description": "用户接受 AI 建议映射时传 true，映射置信度不再阻断预演"
            }
        }))],
        ["elt_import", "execute", {
            "type": "object",
            "required": [],
            "properties": {
                "file_paths": file_paths,
                "run_id": {"type": "string", "description": "单个预演编号"},
                "preview_revision": revision,
                "preview_revisions": {
                    "type": "object",
                    "minProperties": 1,
                    "additionalProperties": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "description": "run_ids 中每个已有预演编号对应的精确已核对版本，不能遗漏"
                },
                "run_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 50,
                    "description": "整批预演编号（最多 50 个），与 run_id 二选一"
                },
                "valid_rows_only": {"type": "boolean"},
                "accept_suggested": {
                    "type": "boolean",
                    "description": "用户明确接受 AI 建议映射时传 true，可免去逐字段确认"
                }
            },
            "dependentRequired": {"run_id": ["preview_revision"], "run_ids": ["preview_revisions"]}
        }],

        ["excel_import", "execute_import", {
            "type": "object",
            "oneOf": [{"required": ["run_id"]}, {"required": ["pending_import_id"]}],
            "dependentRequired": {"run_id": ["preview_revision"]},
            "not": {
                "anyOf": [
                    {"required": ["run_ids"]},
                    {"required": ["file_paths"]},
                    {"required": ["preview_revisions"]}
                ]
            },
            "properties": {
                "run_id": {
                    "type": "string",
                    "minLength": 1,
                    "pattern": r##"^[^,;，；\s]+$"##,
                    "description": "elt_import.preview 返回的预演编号，按已核对预演执行导入"
                },
                "preview_revision": revision,
                "valid_rows_only": {"type": "boolean"},
                "pending_import_id": {"type": "string"}
            }
        }],
        ["excel_import", "import_records", object(&["records"], json!({"records": "array", "source": "string"}))],

        ["excel_analyzer", "analyze", object(&["file_path"], json!({
            "file_path": "string", "sheet_name": "string", "output_json": "string"
        }))],

        ["excel_toolkit", "view", "excel_toolkit_view"],
        ["excel_toolkit", "merged", "excel_toolkit_merged"],
        ["excel_toolkit", "styles", "excel_toolkit_view"],
        ["excel_toolkit", "structure", "excel_toolkit_merged"],

        ["label_template_generator", "execute", object(&["image_path"], json!({
            "image_path": "string", "class_name": "string", "output_file": "string",
            "enable_ocr": "boolean", "verbose": "boolean"
        }))],

        ["document_template", "create", object(&[], json!({
            "name": "string", "template_name": "string", "template_type": "string",
            "business_scope": "string", "category": "string", "source": "string",
            "file_path": "string", "original_file_path": "string", "fields": "array",
            "preview_data": "object"
        }))],
        ["document_template", "update", object(&["id"], json!({
            "id": {"not": {"type": "null"}}, "name": "string", "template_name": "string",
            "template_type": "string", "business_scope": "string", "category": "string",
            "source": "string", "file_path": "string", "original_file_path": "string",
            "fields": "array", "preview_data": "object", "enforce_scope_match": "boolean",
            "replace_mode": "boolean"
        }))],
        ["document_template", "delete", object(&["id"], json!({"id": {"not": {"type": "null"}}}))],
        ["document_template", "list", object(&[], json!({
            "query": "string", "name": "string", "category": "string",
            "template_type": "string", "business_scope": "string",
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}
        }))],
        ["document_template", "clear", object(&[], json!({}))],
        ["document_template", "ingest", "document_template_ingest"],
        ["document_template", "upload", "document_template_ingest"],

        ["dataset_rag", "query", object(&["dataset_id", "query"], json!({
            "dataset_id": "string", "query": "string", "tenant_id": "string",
            "top_k": "integer", "version": "string", "metadata_filter": "object",
            "rerank": "boolean", "include_answer": "boolean"
        }))],
        ["dataset_rag", "ingest_document", object(&["dataset_id"], json!({
            "dataset_id": "string", "source": "string", "text": "string",
            "file_path": "string", "document_id": "string", "tenant_id": "string",
            "version": "string", "version_label": "string",
            "chunk_strategy": {"type": "string", "enum": ["semantic", "fixed"]},
            "chunk_size": "integer", "chunk_overlap": "integer", "metadata": "object",
            "access_context": "object"
        }))],
        ["dataset_rag", "diff_versions", object(&["dataset_id", "source", "from_version"], json!({
            "dataset_id": "string", "source": "string", "tenant_id": "string",
            "from_version": "string", "to_version": "string", "access_context": "object"
        }))],
        ["dataset_rag", "rollback_version", object(&["dataset_id", "source", "target_version"], json!({
            "dataset_id": "string", "source": "string", "tenant_id": "string",
            "target_version": "string", "metadata": "object", "access_context": "object"
        }))],
        ["dataset_rag", "rebuild_index", object(&["dataset_id"], json!({
            "dataset_id": "string", "tenant_id": "string", "metadata_filter": "object",
            "background": "boolean", "max_attempts": "integer", "access_context": "object"
        }))],
        ["dataset_rag", "cancel_rebuild", object(&["dataset_id", "job_id"], json!({
            "dataset_id": "string", "job_id": "string", "access_context": "object"
        }))],

        ["sales", "quote", "sales_quote"],

        ["dataset_rag", "delete_document", object(&["dataset_id", "document_id"], json!({
            "dataset_id": "string", "document_id": "string", "access_context": "object"
        }))],
        ["dataset_rag", "update_document_acl", object(&["dataset_id", "document_id", "acl"], json!({
            "dataset_id": "string", "document_id": "string",
            "acl": {"type": "object", "minProperties": 0}, "access_context": "object"
        }))],
        ["dataset_rag", "clear_dataset", object(&["dataset_id"], json!({
            "dataset_id": "string", "tenant_id": "string", "access_context": "object"
        }))],

        ["memory_v2", "propose_candidate", closed(object(&["memory_type", "key", "value"], json!({
            "memory_type": {"type": "string", "enum": ["preference", "entity", "episodic"]},
            "type": "string", "key": "string", "value": {}, "source": "string",
            "confidence": "number", "evidence": "array"
        })))],
        ["memory_v2", "confirm", closed(object(&["memory_id"], json!({"memory_id": "string", "correction": "object"})))],
        ["memory_v2", "reject", "memory_v2_reject"],
        ["memory_v2", "correct", closed(object(&["memory_id"], json!({
            "memory_id": "string", "key": "string", "value": {}, "reason": "string"
        })))],
        ["memory_v2", "delete", "memory_v2_reject"],

        ["template_extract", "extract", object(&["file_path"], json!({
            "file_path": "string", "sheet_name": "string", "template_name": "string",
            "template_scope": "string"
        }))],

        ["unit_products_import", "execute_import", object(&["saved_name", "unit_name"], json!({
            "saved_name": "string", "unit_name": "string",
            "create_purchase_unit": "boolean", "skip_duplicates": "boolean"
        }))],

        ["excel_vector_index", "execute", object(&["file_path"], json!({
            "file_path": "string", "index_name": "string", "index_id": "string"
        }))],
        ["excel_vector_index", "query", object(&["index_id", "query"], json!({
            "index_id": "string", "query": "string", "top_k": "integer"
        }))],

        ["ocr", "recognize", "ocr_recognize"],
        ["ocr", "request", object(&["request_id", "image_url"], json!({
            "request_id": "string", "image_url": "string", "ocr_type": "string"
        }))],
        ["ocr", "extract", "ocr_extract"],
        ["ocr", "analyze", "ocr_extract"],
        ["ocr", "recognize_and_extract", "ocr_recognize"],
    ]);

    let orders = json!([["sales", "create_order", "sales_quote"],]);

    let desktop = json!([
        ["desktop_automation", "computer_status", {"type": "object", "properties": {}, "additionalProperties": false}],
        ["desktop_automation", "computer_observe", {
            "type": "object",
            "properties": {
                "app_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "pattern": "^[a-z0-9][a-z0-9_-]{0,63}$",
                    "description": "只观察此宿主登记应用。当前平台适配器无法证明窗口画面隔离，返回未支持；不回退主屏或生成执行快照。"
                },
                "include_controls": {
                    "type": "boolean",
                    "description": "可选。观察前台窗口的 Windows UI Automation 或 macOS 辅助功能控件。"
                },
                "grounding_query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "要定位的控件名称或视觉描述。执行必须另行审批并绑定本次快照。"
                },
                "grounding_mode": {
                    "type": "string",
                    "enum": ["text", "visual"],
                    "description": "默认 text 检查原生控件和本机 OCR。visual 需要 grounding_query，可用本地 UI-TARS 提供只读坐标建议。"
                }
            },
            "additionalProperties": false
        }],
        ["desktop_automation", "computer_result", closed(object(&["request_id"], json!({"request_id": request_id})))],
        ["desktop_automation", "computer_stop", closed(object(&["request_id"], json!({"request_id": request_id})))],
        ["desktop_automation", "computer_execute", closed(object(&["request_id", "target", "steps"], json!({
            "request_id": request_id,
            "target": {"type": "string", "enum": ["browser", "desktop"]},
            "snapshot_id": {
                "type": "string",
                "description": "desktop 必须使用 computer_observe 最新返回的 snapshot_id，120秒内且仅用一次"
            },
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "required": ["action"],
                    "properties": {"action": {"type": "string"}}
                },
                "description": r##"browser: navigate(url), click(target), hover(target) 展开悬停菜单，dblclick(target) 双击表格单元格等控件，fill(target,text), press(target,key), select(target,value), check(target,checked); target 如 {"role":"button","name":"保存"}、{"label":"姓名"}、{"test_id":"save"} 或 {"selector":"#save"}。desktop: click(x,y), move(x,y), drag(x,y,to_x,to_y), type(text), press(keys), scroll(x,y,clicks)；唯一文字目标可单步 click_text(text)，使用同一文字查询的快照；目标移动时检查 recovery.snapshot_id 并发起新的审批。Windows 和 macOS 可对原生控件快照中的唯一按钮单步 invoke_button(automation_id)。本地视觉模型给出候选点后，可单步 click_visual(query,x,y)，提交原查询和已审核的输入坐标；界面变化后需要重新观察和审批。Windows 和 Linux X11 的另存为对话框可在已聚焦且支持绝对路径的文件名框中执行 type_output_path()、press(["enter"])，同时声明 output_file。macOS 先用 computer_observe(include_controls=true) 确认 native_controls.native_save_panel 为 true；保持原生保存面板的文件名框聚焦，用相同步骤和 output_file 存入任务目录。坐标使用截图返回的 input_width/input_height。"##
            },
            "verification": {
                "type": "object",
                "description": r##"browser 后置回读 {"kind":"text|value|url|visible|checked","target":{...},"expected":...}，url 不带 target，visible/checked 的 expected 为布尔值。desktop 为 {"pixels":[{"x":0,"y":0,"rgb":[0,0,0],"tolerance":0}]}，像素为截图物理坐标，仅证明视觉条件。也可独立声明 {"sales_order_state":{"order_id":42,"from":"quote","to":"confirmed"}}，按当前租户和销售权限核对指定订单的前后状态。文件后置条件 {"output_file":{"name":"report.csv","size_bytes":42,"sha256":"<64位小写十六进制>"}} 核对 1 字节至 1 MiB 的新 TXT 或 CSV，并归档到本任务。未提供时任务保持未核验。"##
            }
        })))],
    ]);

    json!({
        "shared":shared,
        "reports": reports(),
        "history":history,
        "business":business,
        "operations":operations,
        "documents":documents,
        "orders":orders,
        "desktop":desktop,
    })
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn input_schemas() -> String {
    catalog().to_string()
}
