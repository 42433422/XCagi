//! Codex tools/src/json_schema/types.rs primitive and union types.
//! Full contract validation stays with Draft202012Validator. This also serves
//! XCAGI's legacy output checks and workflow state declarations.
#[cfg(feature = "python")]
pub(crate) mod validation;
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

/// Compare the projection with the original execution copy before normalization.
/// The native cloner preserves scalar identities. Never treat Python's True, 1,
/// 1.0 or signed zeros as interchangeable. Unusual Mod data takes both checks.
#[cfg(feature = "python")]
#[pyfunction]
pub fn same_contract_input(projected: &Bound<'_, PyAny>, original: &Bound<'_, PyAny>) -> bool {
    contract_tree::<false>(projected, original, 64, &mut 65536)
}

// Fast positive proof only. Unusual Mod data and oversized numbers continue
// through the original JSON encoder, including its digit and depth checks.
#[cfg(feature = "python")]
#[pyfunction]
pub fn plain_contract_json(payload: &Bound<'_, PyAny>) -> bool {
    contract_tree::<true>(payload, payload, 64, &mut 65536)
}

#[cfg(feature = "python")]
fn contract_tree<const JSON: bool>(
    a: &Bound<'_, PyAny>,
    b: &Bound<'_, PyAny>,
    depth: u8,
    remaining: &mut usize,
) -> bool {
    if depth == 0 || *remaining == 0 {
        return false;
    }
    *remaining -= 1;
    if a.is(b) {
        if a.is_none() || a.is_exact_instance_of::<PyString>() || a.is_exact_instance_of::<PyBool>()
        {
            return true;
        }
        if a.is_exact_instance_of::<PyInt>() {
            return !JSON || a.extract::<i64>().is_ok();
        }
        if let Ok(n) = a.cast_exact::<PyFloat>() {
            return !JSON || n.value().is_finite();
        }
        if !JSON {
            return false;
        }
    }
    let mut child = |x: &Bound<'_, PyAny>, y: &Bound<'_, PyAny>| {
        contract_tree::<JSON>(x, y, depth - 1, remaining)
    };
    if let Ok(x) = a.cast_exact::<PyList>() {
        if JSON {
            return x.iter().all(|v| child(&v, &v));
        }
        return b.cast_exact::<PyList>().is_ok_and(|y| {
            x.len() == y.len() && x.iter().zip(y.iter()).all(|(v, w)| child(&v, &w))
        });
    }
    if let Ok(x) = a.cast_exact::<PyDict>() {
        if JSON {
            return x
                .iter()
                .all(|(k, v)| k.is_exact_instance_of::<PyString>() && child(&v, &v));
        }
        return b.cast_exact::<PyDict>().is_ok_and(|y| {
            x.len() == y.len()
                && x.iter().zip(y.iter()).all(|((k, v), (l, w))| {
                    k.is(&l) && k.is_exact_instance_of::<PyString>() && child(&v, &w)
                })
        });
    }
    false
}

#[cfg(feature = "python")]
fn null_or_integer(v: &Bound<'_, PyAny>) -> bool {
    v.is_none() || v.is_exact_instance_of::<PyInt>() || v.is_exact_instance_of::<PyBool>()
}

// Preserve aliases within a schema but never share mutable data across tools.
#[cfg(feature = "python")]
#[pyfunction]
pub fn clone_contract<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    type Item<'py> = Bound<'py, PyAny>;
    fn copy<'py>(
        v: &Item<'py>,
        memo: &mut std::collections::HashMap<usize, Item<'py>>,
        depth: u8,
    ) -> PyResult<Option<Item<'py>>> {
        if null_or_integer(v)
            || v.is_exact_instance_of::<PyString>()
            || v.is_exact_instance_of::<PyFloat>()
        {
            return Ok(Some(v.clone()));
        }
        if depth == 0 {
            return Ok(None);
        }
        let key = v.as_ptr() as usize;
        if let Some(prior) = memo.get(&key) {
            return Ok(Some(prior.clone()));
        }
        if let Ok(d) = v.cast_exact::<PyDict>() {
            let out = PyDict::new(v.py());
            memo.insert(key, out.clone().into_any());
            for (k, child) in d.iter() {
                if !k.is_exact_instance_of::<PyString>() {
                    return Ok(None);
                }
                let Some(c) = copy(&child, memo, depth - 1)? else {
                    return Ok(None);
                };
                out.set_item(k, c)?;
            }
            return Ok(Some(out.into_any()));
        }
        if let Ok(l) = v.cast_exact::<PyList>() {
            let out = PyList::empty(v.py());
            memo.insert(key, out.clone().into_any());
            for child in l.iter() {
                let Some(c) = copy(&child, memo, depth - 1)? else {
                    return Ok(None);
                };
                out.append(c)?;
            }
            return Ok(Some(out.into_any()));
        }
        Ok(None)
    }
    if let Some(out) = copy(value, &mut Default::default(), 64)? {
        return Ok(out);
    }
    // Mod-defined classes and copy hooks require CPython's full object protocol.
    static COPY: pyo3::sync::PyOnceLock<Py<PyAny>> = pyo3::sync::PyOnceLock::new();
    COPY.import(value.py(), "copy", "deepcopy")?.call1((value,))
}

// Codex tui/src/ui_tree/decode.rs uses an explicit stack and separate node
// and UTF-8 budgets. Check before encoding here: Mod inputs may be cyclic.
#[cfg(feature = "python")]
#[pyfunction]
pub fn contract_json_shape(
    value: &Bound<'_, PyAny>,
    max_bytes: usize,
    max_depth: usize,
    max_nodes: usize,
    error: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let py = value.py();
    let reject = |code: &str, msg: &str| error.call1((code, msg)).map(PyErr::from_value);
    let invalid = |msg| reject("contract_json_invalid", msg);
    let limit = |msg| reject("contract_json_limit", msg);
    let mut pending = vec![(value.clone(), 0)];
    let mut nodes = 0;
    let mut text_bytes = 0;
    while let Some((v, depth)) = pending.pop() {
        nodes += 1;
        if nodes > max_nodes || depth > max_depth {
            return Err(limit("合同 JSON 层级或节点数超限")?);
        }
        if null_or_integer(&v) {
            continue;
        }
        if let Ok(s) = v.cast_exact::<PyString>() {
            let too_long = || limit("合同 JSON 字节数超限");
            if v.len()? > max_bytes {
                return Err(too_long()?);
            }
            text_bytes += match s.to_str() {
                Ok(text) => text.len(),
                Err(e) if e.is_instance_of::<pyo3::exceptions::PyUnicodeError>(py) => {
                    let err = invalid("合同含无效 Unicode")?;
                    err.set_cause(py, Some(e));
                    return Err(err);
                }
                Err(e) => return Err(e),
            };
            if text_bytes > max_bytes {
                return Err(too_long()?);
            }
        } else if let Ok(n) = v.cast_exact::<PyFloat>() {
            if !n.value().is_finite() {
                return Err(invalid("合同不能包含非有限数值")?);
            }
        } else {
            let dict = v.is_instance(py.get_type::<PyDict>().as_any())?;
            if !dict && !v.is_instance(py.get_type::<PyList>().as_any())? {
                return Err(invalid("合同必须使用 JSON 原生类型")?);
            }
            if v.len()? > max_nodes {
                return Err(limit("合同 JSON 节点数超限")?);
            }
            // Honor subclass iteration hooks. Check keys first, visit values
            // before counting keys (LIFO), and count repeated references.
            let children = if dict {
                for key in v.try_iter()? {
                    if !key?.is_exact_instance_of::<PyString>() {
                        return Err(invalid("合同 JSON 的键必须是字符串")?);
                    }
                }
                for key in v.try_iter()? {
                    pending.push((key?, depth + 1));
                }
                v.call_method0(pyo3::intern!(py, "values"))?
            } else {
                v
            };
            for child in children.try_iter()? {
                pending.push((child?, depth + 1));
            }
        }
    }
    Ok(())
}
