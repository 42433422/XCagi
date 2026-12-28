//! Ordered tool inputs. The host overlays imported business and runtime contracts.
use crate::schema::object;
use serde_json::{json, Value};

fn closed(mut schema: Value) -> Value {
    schema["additionalProperties"] = json!(false);
    schema
}

pub fn catalog() -> Value {
    serde_json::from_str(crate::schema::input_catalog()).expect("validated tool schema catalog")
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn input_schemas() -> &'static str {
    crate::schema::input_catalog()
}

/// Structured output for the existing AI intake stages. Target names come
/// from the live model hints so the allowed labels cannot drift apart.
pub fn intake(targets: &[String]) -> Value {
    let rows = |key: &str, required: &[&str], props| {
        let item = closed(object(required, props));
        closed(object(
            &[key],
            json!({(key): {"type": "array", "items": item}}),
        ))
    };
    json!({
        "regions": rows("regions", &["region_id", "role", "confidence", "reason"], json!({
            "region_id": "string", "role": "string", "customer_name": "string",
            "contact_person": "string", "confidence": "number", "reason": "string"
        })),
        "mapping": rows("mappings", &["source", "target", "confidence", "reason"], json!({
            "source": "string", "target": "string", "transform": "string", "confidence": "number", "reason": "string"
        })),
        "row": rows("items", &["index", "action", "reason"], json!({"index": "integer", "action": "string", "reason": "string"})),
        "business": object(&["rows"], json!({"rows": {"type": "array", "items": {"type": "object"}}})),
        "knowledge": object(&["content"], json!({"title": "string", "content": "string"})),
        "target": {"type": "object", "additionalProperties": false, "required": ["target_type", "confidence", "reason"],
            "properties": {"target_type": {"type": "string", "enum": targets}, "confidence": {"type": "number"}, "reason": {"type": "string"}}},
        "table": {"type": "object", "additionalProperties": false, "required": ["is_table", "table_name", "confidence", "columns"],
            "properties": {
                "is_table": {"type": "boolean"}, "table_name": {"type": "string"}, "confidence": {"type": "number"},
                "columns": {"type": "array", "items": {"type": "object", "additionalProperties": false,
                    "required": ["source", "type", "role"], "properties": {
                        "source": {"type": "string"}, "name": {"type": "string"},
                        "type": {"type": "string", "enum": ["string", "number", "integer", "date", "boolean"]},
                        "role": {"type": "string", "enum": ["key", "dimension", "measure", "text", "ignore"]}
                    }}},
                "dedupe_keys": {"type": "array", "items": {"type": "string"}}, "reason": {"type": "string"}
            }
        }
    })
}

pub fn attachments(operations: &[String]) -> Value {
    let id = json!({"type": "string", "description": "附件工件 id"});
    let sheet = json!({"type": "string", "description": "工作表名称"});
    let tool = |name: &str, description: &str, properties: Value, required: &[&str]| {
        json!({"name": name, "description": description, "parameters": {
            "type": "object", "properties": properties, "required": required
        }})
    };
    json!([
        tool(
            "list_attachments",
            "列出当前会话可用的附件工件（id、文件名、sheet 数、数据行总数）。",
            json!({}),
            &[]
        ),
        tool(
            "describe_attachment",
            "查看指定附件的每个工作表名称、列名与数据行数。",
            json!({"artifact_id": id}),
            &["artifact_id"]
        ),
        tool(
            "read_slice",
            "按行窗口读取某个工作表的数据行，limit 最大 200 行。",
            json!({
                "artifact_id": id, "sheet": sheet, "start": {"type": "integer", "description": "起始数据行下标，默认 0"},
                "limit": {"type": "integer", "description": "返回行数，默认 50，最大 200"}
            }),
            &["artifact_id", "sheet"]
        ),
        tool(
            "search_rows",
            "在附件所有工作表的单元格文本中做不区分大小写的包含匹配。",
            json!({
                "artifact_id": id, "query": {"type": "string", "description": "要查找的文本"},
                "limit": {"type": "integer", "description": "命中上限，默认 20，最大 50"}
            }),
            &["artifact_id", "query"]
        ),
        tool(
            "aggregate_rows",
            "按列做数值聚合：count/sum/avg/min/max，非数值行自动跳过。",
            json!({
                "artifact_id": id, "sheet": sheet, "column": {"type": "string", "description": "列名（表头文本）"},
                "op": {"type": "string", "enum": operations, "description": "聚合方式"}
            }),
            &["artifact_id", "sheet", "column", "op"]
        )
    ])
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    use pyo3::prelude::*;
    #[pyfunction]
    fn intake_schemas(targets: Vec<String>) -> String {
        intake(&targets).to_string()
    }
    #[pyfunction]
    fn attachment_tools(operations: Vec<String>) -> String {
        attachments(&operations).to_string()
    }
    m.add_function(wrap_pyfunction!(intake_schemas, m)?)?;
    m.add_function(wrap_pyfunction!(attachment_tools, m)?)
}
