//! XCAGI tool output contracts. Preserve the declaration and field order used
//! in planner prompts, including the two result shapes without a message.
use serde_json::{json, Value};

fn required(keys: &[&str], fields: Value) -> Value {
    let mut properties = json!({"success": "boolean", "message": "string"});
    if let Value::Object(fields) = fields {
        for (key, value) in fields {
            properties[key] = value;
        }
    }
    crate::schema::object(keys, properties)
}

fn result(fields: Value) -> Value {
    required(&["success"], fields)
}

pub fn catalog() -> Value {
    let elt_data = json!({
        "type": "object",
        "properties": {
            "run_id": {"type": "string"},
            "preview_revision": {"type": ["string", "null"]},
            "target_type": {"type": "string"},
            "status": {"type": "string"},
            "total_rows": {"type": "integer"},
            "new_rows": {"type": "integer"},
            "update_rows": {"type": "integer"},
            "skip_rows": {"type": "integer"},
            "error_rows": {"type": "integer"},
            "executed_rows": {"type": "integer"},
            "template_id": {"type": "string"},
            "template_name": {"type": "string"},
            "mapping_pending": {"type": "array", "items": {"type": "string"}},
            "executable": {"type": "boolean"},
            "error_row_details": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "sheet": {"type": "string"},
                        "row": {"type": "integer"},
                        "message": {"type": "string"}
                    }
                }
            }
        },
        "description": "ELT 预演/执行摘要；后续执行请引用 preview.data.run_id"
    });
    let elt = result(json!({"data": elt_data}));
    let write = result(json!({"data": "object", "error": "string"}));
    let delete_row =
        result(json!({"deleted_count": "integer", "data": "object", "error": "string"}));
    let clear = result(json!({"deleted_count": "integer", "error": "string"}));
    let warehouse = result(json!({"id": "integer", "data": "object", "error": "string"}));
    let ocr = result(json!({"data": "object", "error_code": "string"}));
    let sequence = result(json!({"sequence": "integer", "data": "object", "error": "string"}));
    let http = result(json!({"data": "object", "http_status_code": "integer"}));
    let backup = result(json!({"backup_file": "string", "http_status_code": "integer"}));
    let read = required(&["success", "data"], json!({"data": "object"}));
    let template = result(json!({"template": "object", "http_status_code": "integer"}));
    let ingest = result(json!({
        "ingested": "boolean",
        "template": "object",
        "analyzed": "object",
        "http_status_code": "integer"
    }));
    let memory = result(json!({"memory": "object"}));
    json!({"default": result(json!({"data": {}})), "tools": {
        "conversation_history": {
            "read": result(json!({
                "data": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string"},
                        "revision": {"type": "integer"},
                        "messages": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "integer"},
                                    "role": {"type": "string"},
                                    "content": {"type": "string"},
                                    "offset": {"type": "integer"},
                                    "total_chars": {"type": "integer"},
                                    "next_offset": {},
                                    "content_complete": {"type": "boolean"}
                                }
                            }
                        },
                        "has_more": {"type": "boolean"},
                        "next_before_id": {},
                        "next_after_id": {}
                    }
                }
            })),
        },
        "elt_import": {
            "preview": elt,
            "execute": elt,
        },
        "sales": {
            "query": json!({
                "type": "object",
                "required": ["success", "data"],
                "properties": {
                    "success": {"type": "boolean"},
                    "data": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "order_no": {"type": "string"},
                                "customer_name": {"type": "string"},
                                "created_at": {"type": "string"},
                                "state": {"type": "string"},
                                "total_amount": {"type": "number"}
                            }
                        },
                        "description": "销售订单明细数组；完整数组引用 node.data，不存在 data.orders"
                    },
                    "total": {"type": "integer"},
                    "summary": {
                        "type": "object",
                        "properties": {"count": {"type": "integer"}, "amount": {"type": "number"}}
                    }
                }
            }),
        },
        "business_db": {
            "read": required(&["success", "data"], json!({"data": "array", "error": "string"})),
            "write": write,
        },
        "customers": {
            "create": result(json!({"created": "boolean", "data": "object", "raw": "object", "error": "string"})),
            "update": write,
            "delete": delete_row,
            "batch_delete": result(json!({
                "deleted": "integer", "deleted_count": "integer", "skipped": "array",
                "data": "object", "error": "string"
            })),
            "clear": clear,
        },
        "products": {
            "create": result(json!({"created": "boolean", "raw": "object", "data": "object", "error": "string"})),
            "update": write,
            "delete": write,
            "batch_create": write,
            "batch_delete": result(json!({
                "deleted": "integer", "deleted_count": "integer", "skipped": "array",
                "data": "object", "status_code": "integer", "error_code": "string",
                "error": "string"
            })),
            "clear": clear,
        },
        "materials": {
            "create": result(json!({"data": "object", "created": "boolean", "error": "string"})),
            "update": write,
            "delete": result(json!({"data": "object", "deleted_count": "integer", "error": "string"})),
            "batch_delete": result(json!({
                "deleted_count": "integer", "data": "object", "warning": "string",
                "error": "string"
            })),
            "clear": clear,
        },
        "inventory": {
            "create_storage_location": warehouse,
            "update_storage_location": write,
            "create_warehouse": warehouse,
            "update_warehouse": write,
            "delete_warehouse": write,
            "stock_in": write,
            "stock_out": write,
            "transfer": write,
        },
        "purchase": {
            "create_supplier": write,
            "update_supplier": write,
            "delete_supplier": write,
            "create_order": write,
            "update_order": write,
            "approve_order": write,
            "cancel_order": write,
            "create_inbound": write,
        },
        "finance": {
            "create_transaction": write,
            "update_transaction": write,
            "delete_transaction": write,
        },
        "employee": {
            "list": required(&["success", "data"], json!({"data": "array"})),
            "execute": required(&["success", "message", "data"], json!({
                "data": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "员工实际生成且经工作区校验的唯一输出文件路径；无文件或多文件时不提供"}
                    }
                },
                "employee_id": "string"
            })),
            "context": required(&["success", "message", "data"], json!({
                "data": "object", "employee_id": "string"
            })),
        },
        "excel_import": {
            "execute_import": result(json!({"imported_count": "integer", "data": elt_data})),
            "import_records": result(json!({"imported_count": "integer", "data": "object"})),
        },
        "unit_products_import": {
            "execute_import": result(json!({
                "created_customers": "integer", "created_products": "integer", "data": "object"
            })),
        },
        "generate_office_document": {
            "execute": required(&["success", "file_name", "download_url", "artifacts"], json!({
                "file_name": "string", "download_url": "string", "pickup_token": "string",
                "artifacts": "array"
            })),
        },
        "excel_vector_index": {
            "execute": required(&["success", "index_id"], json!({
                "index_id": "string", "excel_vector_index_id": "string",
                "excel_index_id": "string", "chunk_count": "integer", "row_count": "integer",
                "error": "string"
            })),
            "query": result(json!({"index_id": "string", "query": "string", "hits": "array", "error": "string"})),
        },
        "ocr": {
            "recognize": result(json!({
                "text": "string", "file_path": "string", "confidence": "number",
                "artifacts": "array", "error_code": "string"
            })),
            "request": required(&["success", "request_id", "event", "published"], json!({
                "request_id": "string", "image_url": "string", "ocr_type": "string",
                "user_id": "string", "event": "string", "published": "boolean",
                "error_code": "string"
            })),
            "extract": ocr,
            "analyze": ocr,
            "recognize_and_extract": result(json!({
                "text": "string", "data": "object", "analysis": "object", "artifacts": "array",
                "error_code": "string"
            })),
        },
        "shipment_records": {
            "create": result(json!({
                "data": "object", "record_id": "integer", "order_id": "integer", "error": "string"
            })),
            "update": write,
            "delete": delete_row,
            "clear": result(json!({"deleted_count": "integer", "failed_count": "integer", "error": "string"})),
        },
        "shipment_orders": {
            "generate": result(json!({
                "file_path": "string", "doc_name": "string", "record_id": "integer",
                "order_id": "integer", "data": "object", "error": "string"
            })),
            "generate_batch": required(&["success", "data"], json!({"data": "object", "error": "string"})),
            "print": required(&["success", "file_path", "updated"], json!({
                "file_path": "string", "updated": "boolean", "printed_at": "string",
                "warning": "string", "error": "string"
            })),
            "clear_shipment": result(json!({
                "purchase_unit": "string", "cleared_count": "integer", "deleted_count": "integer",
                "data": "object", "error": "string"
            })),
            "set_sequence": sequence,
            "reset_sequence": sequence,
            "clear_all": result(json!({
                "cleared_count": "integer", "deleted_count": "integer", "data": "object",
                "error": "string"
            })),
            "delete": result(json!({
                "deleted_id": "integer", "deleted_count": "integer", "data": "object",
                "error": "string"
            })),
        },
        "print": {
            "print_document": result(json!({
                "file_path": "string",
                "printer": {},
                "printer_name": "string", "status": "string", "job_id": "string",
                "error_code": "string", "error": "string"
            })),
            "print_label": result(json!({
                "file_path": "string",
                "printer": {},
                "printer_name": "string", "copies": "integer", "status": "string",
                "require_confirm": "boolean", "job_id": "string", "error_code": "string",
                "error": "string"
            })),
            "test": result(json!({
                "printer_name": "string", "status": "string", "error_code": "string",
                "error": "string"
            })),
            "save_printer_selection": result(json!({
                "selection": "object", "document_printer": "string", "label_printer": "string",
                "document": {},
                "label": {},
                "error_code": "string", "error": "string"
            })),
            "workflow_label_dispatch": result(json!({
                "model_number": "string", "product_name": "string", "quantity": "integer",
                "file_path": "string", "status": "string", "job_id": "string",
                "error_code": "string", "error": "string"
            })),
        },
        "business_event": {
            "print_label": required(&["success", "job_id", "event"], json!({"job_id": "string", "event": "string"})),
            "inventory_update": required(&["success", "event"], json!({"event": "string"})),
            "shipment_create": required(&["success", "event", "published"], json!({
                "event": "string", "published": "boolean"
            })),
        },
        "system_maintenance": {
            "set_default_printer": http,
            "enable_startup": http,
            "disable_startup": http,
            "backup_database": result(json!({"backup_file": "string", "data": "object", "http_status_code": "integer"})),
            "delete_database_backup": backup,
            "restore_database": backup,
            "clear_performance_cache": result(json!({"http_status_code": "integer"})),
            "invalidate_performance_cache": http,
            "reinitialize_performance": http,
        },
        "excel_analysis": {
            "read": read,
            "structure": json!({
                "type": "object",
                "required": ["success", "data"],
                "properties": {
                    "success": {"type": "boolean"},
                    "data": {
                        "type": "object",
                        "required": ["row_count", "column_count", "columns", "dtypes", "sample_rows"],
                        "properties": {
                            "sheet_names": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "工作簿中的工作表名。列、类型和样例仅对应返回的 sheet_name。"
                            },
                            "row_count": {"type": "integer"},
                            "column_count": {"type": "integer"},
                            "columns": {"type": "array", "items": {"type": "string"}},
                            "dtypes": {"type": "object"},
                            "sample_rows": {"type": "array", "maxItems": 3}
                        }
                    }
                }
            }),
            "query": read,
        },
        "excel_analyzer": {
            "analyze": required(&["success", "file_path"], json!({
                "file_path": "string", "file": "string", "sheet": "string", "structure": "object",
                "zones": "array", "merged_cells": "array", "editable_ranges": "array",
                "cells": "object", "output_file": "string"
            })),
        },
        "excel_toolkit": {
            "view": required(&["success", "file_path"], json!({
                "file_path": "string", "file": "string", "sheet": "string", "structure": "object",
                "content": "array", "row_count": "integer"
            })),
            "merged": required(&["success", "file_path"], json!({
                "file_path": "string", "file": "string", "sheet": "string",
                "merged_cells": "array", "count": "integer"
            })),
            "styles": required(&["success", "file_path"], json!({
                "file_path": "string", "file": "string", "sheet": "string", "styles": "array"
            })),
            "structure": required(&["success", "file_path"], json!({
                "file_path": "string", "file": "string", "sheet_names": "array",
                "current_sheet": "string", "structure": "object", "columns": "array"
            })),
        },
        "label_template_generator": {
            "execute": result(json!({
                "image_path": "string", "analysis": "object", "ocr_result": "object",
                "code": "string", "output_file": "string", "output_error": "string"
            })),
        },
        "document_template": {
            "create": template,
            "update": template,
            "delete": result(json!({"deleted": "object", "http_status_code": "integer"})),
            "list": result(json!({
                "count": "integer", "total": "integer", "templates": "array", "matched": "object",
                "http_status_code": "integer"
            })),
            "clear": result(json!({
                "deleted_templates": "integer", "skipped_templates": "integer",
                "http_status_code": "integer"
            })),
            "ingest": ingest,
            "upload": ingest,
        },
        "template_extract": {
            "extract": required(&["success", "file_path", "fields", "sample_rows"], json!({
                "file_path": "string", "sheet_names": "array", "fields": "array",
                "sample_rows": "array", "grid_preview": "object", "grid_style_cache": "object",
                "sheets": "array", "artifacts": "array", "error_code": "string"
            })),
        },
        "dataset_rag": {
            "query": required(&["success", "dataset_id", "query", "chunks", "citations", "answer"], json!({
                "dataset_id": "string", "query": "string",
                "answer": {"type": "string", "minLength": 0},
                "chunks": "array", "citations": "array", "tenant_id": "string",
                "version": "string", "vector_backend_used": "boolean", "index": "object",
                "error_code": "string"
            })),
            "ingest_document": required(&["success", "dataset_id"], json!({
                "dataset_id": "string", "document": "object", "chunk_count": "integer",
                "error_code": "string"
            })),
            "diff_versions": required(&["success", "dataset_id"], json!({
                "dataset_id": "string", "source": "string", "tenant_id": "string",
                "from_document": "object", "to_document": "object",
                "from_version": {},
                "to_version": {},
                "changed": "boolean", "added_lines": "array", "removed_lines": "array",
                "diff": "array", "error_code": "string"
            })),
            "rollback_version": required(&["success", "dataset_id"], json!({
                "dataset_id": "string", "document": "object", "chunk_count": "integer",
                "rolled_back_from": "object", "error_code": "string"
            })),
            "rebuild_index": required(&["success", "dataset_id"], json!({
                "dataset_id": "string", "job": "object", "background": "boolean",
                "error_code": "string"
            })),
            "cancel_rebuild": required(&["success", "dataset_id"], json!({
                "dataset_id": "string", "job_id": "string", "job": "object", "error_code": "string"
            })),
            "delete_document": required(&["success", "dataset_id", "document_id"], json!({
                "dataset_id": "string", "document_id": "string", "deleted_chunks": "integer",
                "error_code": "string"
            })),
            "update_document_acl": required(&["success", "dataset_id", "document_id"], json!({
                "dataset_id": "string", "document_id": "string", "document": "object",
                "acl": "object", "error_code": "string"
            })),
            "clear_dataset": required(&["success", "dataset_id"], json!({
                "dataset_id": "string", "deleted_documents": "integer",
                "deleted_chunks": "integer", "deleted_memories": "integer", "error_code": "string"
            })),
        },
        "memory_v2": {
            "propose_candidate": result(json!({"created": "boolean", "candidate": "object"})),
            "confirm": memory,
            "reject": memory,
            "correct": memory,
            "delete": memory,
        },
    }})
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn output_schemas() -> String {
    catalog().to_string()
}

#[test]
fn nested_results_are_typed_and_independent() {
    let mut all = catalog();
    let tools = &mut all["tools"];
    let data = "/properties/data/properties/run_id/type";
    assert_eq!(
        tools["elt_import"]["preview"].pointer(data).unwrap(),
        "string"
    );
    tools["products"]["update"]["properties"]["data"] = Value::Null;
    assert_eq!(
        tools["materials"]["update"]["properties"]["data"]["type"],
        "object"
    );
    assert!(tools["sales"]["query"]["properties"]
        .get("message")
        .is_none());
}
