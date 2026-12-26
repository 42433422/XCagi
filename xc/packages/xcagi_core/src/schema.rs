//! Codex tools/src/json_schema/types.rs primitive and union types.
//! Full contract validation stays with Draft202012Validator. This also serves
//! XCAGI's legacy output checks and workflow state declarations.
use serde_json::{json, Value};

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
