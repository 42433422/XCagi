//! XCAGI tool compatibility before Draft 2020-12 validation. Keep object
//! identity and Python numeric precision for values produced by earlier steps.
use crate::schema::type_matches;
use pyo3::{
    exceptions::PyRecursionError,
    intern,
    prelude::*,
    types::{PyDict, PyList, PyString, PyTuple},
};
use std::collections::HashSet;
type Obj<'py> = Bound<'py, PyAny>;
type Site<'py> = (Bound<'py, PyTuple>, Obj<'py>);

/// Walk in input order. Shared subtrees can appear at distinct paths; an
/// actual cycle must never exhaust the native stack or suppress a check.
#[pyfunction]
fn reference_sites<'py>(value: &Obj<'py>, unresolved: bool) -> PyResult<Vec<Site<'py>>> {
    let py = value.py();
    let mut stack = vec![(Some(value.clone()), None, 0)];
    let mut active = HashSet::new();
    let mut path: Vec<Obj<'py>> = Vec::new();
    let mut hits = Vec::new();
    while let Some((item, key, depth)) = stack.pop() {
        let Some(item) = item else {
            active.remove(&depth);
            continue;
        };
        path.truncate(depth);
        if let Some(key) = key {
            path.push(key);
        }
        let start = stack.len();
        if let Ok(text) = item.cast::<PyString>() {
            let text = text.to_string_lossy();
            if text.contains("{{") || (!unresolved && text.contains("}}")) {
                hits.push((PyTuple::new(py, &path)?, item));
            }
            continue;
        }
        if let Ok(map) = item.cast::<PyDict>() {
            for (key, child) in map.iter() {
                if !unresolved || !key.eq(intern!(py, "_runtime_context"))? {
                    stack.push((Some(child), Some(key), path.len()));
                }
            }
        } else if let Ok(items) = item.cast::<PyList>() {
            for (i, child) in items.iter().enumerate() {
                stack.push((
                    Some(child),
                    Some(i.into_pyobject(py)?.into_any()),
                    path.len(),
                ));
            }
        }
        if stack.len() > start {
            let id = item.as_ptr() as usize;
            if !active.insert(id) {
                return Err(PyRecursionError::new_err("cyclic tool arguments"));
            }
            stack.push((None, None, id));
            stack[start..].reverse();
        }
    }
    Ok(hits)
}

#[pyfunction]
fn numeric_bound_error(
    key: &Obj<'_>,
    value: &Obj<'_>,
    prop: &Bound<'_, PyDict>,
) -> PyResult<String> {
    let py = prop.py();
    if type_matches(value, intern!(py, "number")) {
        for (name, op, msg) in [
            ("minimum", pyo3::basic::CompareOp::Lt, "低于最小值 "),
            ("maximum", pyo3::basic::CompareOp::Gt, "超过最大值 "),
            ("exclusiveMinimum", pyo3::basic::CompareOp::Le, "必须大于 "),
            ("exclusiveMaximum", pyo3::basic::CompareOp::Ge, "必须小于 "),
        ] {
            if let Some(limit) = prop.get_item(name)? {
                if value.rich_compare(&limit, op)?.is_truthy()? {
                    return Ok(format!("字段 {key} {msg}{limit}"));
                }
            }
        }
    }
    Ok(String::new())
}

#[pyfunction]
fn string_constraint_error(
    key: &Obj<'_>,
    value: &Obj<'_>,
    prop: &Bound<'_, PyDict>,
) -> PyResult<String> {
    let Ok(text) = value.cast::<PyString>() else {
        return Ok(String::new());
    };
    let py = value.py();
    let err = |reason: &str| Ok(format!("字段 {key} {reason}"));
    for (name, min) in [("minLength", true), ("maxLength", false)] {
        if let Some(limit) = prop.get_item(name)? {
            let n = py.get_type::<pyo3::types::PyInt>().call1((&limit,))?;
            if min && n.gt(value.len()?)? {
                return err("短于最小长度");
            }
            if !min && n.lt(value.len()?)? {
                return err(&format!("超过最大长度 {limit}"));
            }
        }
    }
    let fails = |re: &Obj<'_>| -> PyResult<bool> {
        Ok(py
            .import("re")?
            .call_method1("fullmatch", (re, value))?
            .is_none())
    };
    let pattern = dict_field!(prop, "pattern");
    if pattern.is_instance_of::<PyString>() && pattern.is_truthy()? && fails(&pattern)? {
        return err("格式不符合要求");
    }
    match dict_field!(prop, "format").extract::<&str>().ok() {
        Some("date") if fails(intern!(py, r"\d{4}-\d{2}-\d{2}"))? => err("不是日期"),
        Some("phone") if fails(intern!(py, r"1\d{10}"))? => err("不是手机号"),
        Some("email") => {
            let email = text.to_string_lossy();
            let valid = email.split_once('@').is_some_and(|(local, domain)| {
                let mut inner = domain.chars();
                inner.next();
                inner.next_back();
                !local.is_empty() && !domain.contains('@') && inner.as_str().contains('.')
            });
            if !valid
                || email
                    .chars()
                    .any(|c| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
            {
                return err("不是邮箱");
            }
            Ok(String::new())
        }
        _ => Ok(String::new()),
    }
}

/// Only these two legacy conversions can affect the concrete execution
/// payload. All other input acceptance belongs to the standard validator.
#[pyfunction]
fn normalize_field<'py>(
    value: &Obj<'py>,
    key: &Obj<'py>,
    prop: &Bound<'py, PyDict>,
) -> PyResult<Obj<'py>> {
    let py = value.py();
    match dict_field!(prop, "type").extract::<&str>().ok() {
        Some("array")
            if value.is_instance_of::<PyString>()
                && !dict_field!(prop, "x-exact-array").is_truthy()? =>
        {
            if value.call_method0(intern!(py, "strip"))?.is_truthy()? {
                let parts = py
                    .import("re")?
                    .call_method1("split", (r"[,;，；\s]+", value))?;
                let out = PyList::empty(py);
                for part in parts.try_iter()? {
                    let part = part?;
                    if part.is_truthy()? {
                        out.append(part)?;
                    }
                }
                return Ok(out.into_any());
            }
        }
        Some("string")
            if key.eq(intern!(py, "reference_id"))?
                && type_matches(value, intern!(py, "integer")) =>
        {
            return Ok(value.str()?.into_any())
        }
        _ => (),
    }
    Ok(value.clone())
}

// Host-only controls never enter the tool's argument contract. Declared
// business IDs may be passed through, but required IDs use the bound actor.
const CONTROL: [&str; 8] = [
    "skip_approval",
    "auto_approve",
    "approved",
    "permission",
    "permissions",
    "system_prompt",
    "employee_tool_allowlist",
    "_actor_authorization",
];
const IDENTITY: [&str; 10] = [
    "tenant_id",
    "user_id",
    "actor_id",
    "mod_id",
    "active_mod_id",
    "_runtime_context",
    "_actor_authorization",
    "_mod_authorization",
    "local_user_id",
    "authenticated_local_user_id",
];

#[pyfunction]
fn bind_tool_arguments(
    params: &Bound<'_, PyDict>,
    schema: &Obj<'_>,
    context: &Bound<'_, PyDict>,
) -> PyResult<()> {
    let py = params.py();
    for name in CONTROL {
        if params.contains(name)? {
            params.del_item(name)?;
        }
    }
    let schema = schema.cast::<PyDict>().ok();
    let properties = schema
        .map(|s| s.get_item(intern!(py, "properties")))
        .transpose()?
        .flatten();
    let required = schema
        .map(|s| s.get_item(intern!(py, "required")))
        .transpose()?
        .flatten();
    let user = intern!(py, "user_id");
    for key in [user, intern!(py, "tenant_id")] {
        let declared = properties.as_ref().and_then(|p| p.cast::<PyDict>().ok());
        if params.contains(key)?
            && !declared
                .map(|p| p.contains(key))
                .transpose()?
                .unwrap_or(false)
        {
            params.del_item(key)?;
        }
        if let (Some(fields), Some(value)) = (&required, context.get_item(key)?) {
            if fields.is_truthy()? && fields.contains(key)? && !value.is_none() && !value.eq("")? {
                if key.is(user) {
                    params.set_item(key, value.str()?)?;
                } else {
                    params.set_item(key, value)?;
                }
            }
        }
    }
    Ok(())
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use pyo3::types::PyFrozenSet;
    m.add("TOOL_CONTROL_FIELDS", PyFrozenSet::new(m.py(), CONTROL)?)?;
    m.add("QUERY_IDENTITY_FIELDS", PyFrozenSet::new(m.py(), IDENTITY)?)?;
    m.add_function(wrap_pyfunction!(bind_tool_arguments, m)?)?;
    m.add_function(wrap_pyfunction!(reference_sites, m)?)?;
    m.add_function(wrap_pyfunction!(numeric_bound_error, m)?)?;
    m.add_function(wrap_pyfunction!(string_constraint_error, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_field, m)?)
}
