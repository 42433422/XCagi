//! Codex tools/src/json_schema/types.rs primitive and union types.
//! Full contract validation stays with Draft202012Validator. This also serves
//! XCAGI's legacy output checks and workflow state declarations.
use serde_json::{json, Value};
use std::sync::LazyLock;

// Embed only the reviewed document. Resolve local definitions into separate
// objects, preserving order for prompts and existing mutable host overlays.
static CATALOG: LazyLock<(String, String)> = LazyLock::new(|| {
    fn expand(node: &mut Value, definitions: &Value, depth: usize) {
        assert!(depth < 64, "cyclic or deeply nested tool definition");
        if let Some(reference) = node.get("$ref").and_then(Value::as_str) {
            let name = reference
                .strip_prefix("#/$defs/")
                .expect("local definition");
            *node = definitions
                .get(name)
                .expect("known tool definition")
                .clone();
        }
        // Most actions use the same response envelope. The two contracts
        // without a message remain explicit, as do all nonstandard fields.
        if let Some(fields) = node.get("$result").and_then(Value::as_object) {
            let mut props = json!({"success":"boolean","message":"string"});
            props.as_object_mut().unwrap().extend(fields.clone());
            let required = node
                .get("required")
                .cloned()
                .unwrap_or_else(|| json!(["success"]));
            *node = json!({"type":"object","required":required,"properties":props});
        }
        match node {
            Value::Object(fields) => {
                for (key, child) in fields {
                    if key == "properties" {
                        *child = properties(child.take());
                    }
                    expand(child, definitions, depth + 1);
                }
            }
            Value::Array(rows) => rows
                .iter_mut()
                .for_each(|row| expand(row, definitions, depth + 1)),
            _ => {}
        }
    }
    let mut doc: Value = serde_json::from_str(include_str!("tool_schemas.json"))
        .expect("valid embedded tool schemas");
    let defs = doc["$defs"].take();
    for group in ["inputs", "outputs"] {
        expand(&mut doc[group], &defs, 0);
    }
    (doc["inputs"].to_string(), doc["outputs"].to_string())
});

pub(crate) fn input_catalog() -> &'static str {
    &CATALOG.0
}
pub(crate) fn output_catalog() -> &'static str {
    &CATALOG.1
}

pub(crate) fn properties(mut fields: Value) -> Value {
    if let Value::Object(properties) = &mut fields {
        for field in properties.values_mut() {
            if field.is_string() {
                *field = json!({"type": field});
            }
        }
    }
    fields
}

pub(crate) fn object(required: &[&str], fields: Value) -> Value {
    json!({"type":"object", "required":required, "properties": properties(fields)})
}

#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
};

#[cfg(feature = "python")]
#[pyfunction]
pub fn type_matches(value: &Bound<'_, PyAny>, expected: &Bound<'_, PyAny>) -> bool {
    let matches = |name: &str| match name {
        "null" => value.is_none(),
        "object" => value.is_instance_of::<PyDict>(),
        "array" => value.is_instance_of::<PyList>(),
        "string" => value.is_instance_of::<PyString>(),
        "integer" | "number" => {
            (value.is_instance_of::<PyInt>() && !value.is_instance_of::<PyBool>())
                || (name == "number" && value.is_instance_of::<PyFloat>())
        }
        "boolean" => value.is_instance_of::<PyBool>(),
        _ => true, // Legacy schemas may use opaque names.
    };
    if let Ok(types) = expected.cast::<PyList>() {
        return types.iter().any(|item| {
            item.cast::<PyString>()
                .is_ok_and(|name| matches(&name.to_string_lossy()))
        });
    }
    expected
        .cast::<PyString>()
        .map_or(true, |name| matches(&name.to_string_lossy()))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn allows_empty_value(value: &Bound<'_, PyAny>, prop: &Bound<'_, PyAny>) -> PyResult<bool> {
    let Ok(schema) = prop.cast::<PyDict>() else {
        return Ok(false);
    };
    if value.is_none() {
        let Some(kind) = schema.get_item("type")? else {
            return Ok(false);
        };
        return match kind.cast::<PyList>() {
            Ok(names) => names.contains("null"),
            Err(_) => kind.eq("null"),
        };
    }
    Ok(value.is_instance_of::<PyString>()
        && schema.get_item("minLength")?.is_some_and(|n| {
            n.is_exact_instance_of::<PyInt>() && n.extract::<i64>().ok() == Some(0)
        }))
}
