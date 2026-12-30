//! Codex mcp_tool_approval_templates preserves typed values. XCAGI also
//! requires a unique source row or the exact row selected in clarification.
use crate::plan::Record;

pub fn reference<R: Record>(
    outputs: &R,
    tokens: Vec<Option<String>>,
    expected: &str,
    selected: Option<&R>,
    get: impl Fn(&R, &str) -> Result<Option<R>, R::Error>,
) -> Result<(R, String), R::Error> {
    let missing = |reason: String| Ok((outputs.null(), reason));
    let head = tokens.first().map_or(Some(""), Option::as_deref);
    let Some(mut value) = head.map(|key| get(outputs, key)).transpose()?.flatten() else {
        let name = head.filter(|s| !s.is_empty()).unwrap_or("?");
        return missing(format!("引用的步骤 {name} 尚未完成"));
    };
    // Explicit [0], implicit list traversal and scalar extraction share one rule.
    macro_rules! single {
        () => {{
            let Some(mut rows) = value.list() else {
                return missing("的下标无法唯一确定".into());
            };
            let n = rows.len();
            if n == 0 {
                return missing("引用的前序结果为空".into());
            }
            let Some(row) = rows.find(|r| n == 1 || selected.is_some_and(|s| r.identical(s)))
            else {
                let reason = format!("引用的前序结果有 {n} 条，无法确定是哪一条");
                return Ok((value.clone(), reason));
            };
            row
        }};
    }
    'path: for part in tokens.into_iter().skip(1) {
        let Some(key) = part else {
            value = single!();
            continue;
        };
        // Preserve the historical bound for unwrapping a data envelope and row.
        for _ in 0..3 {
            if value.is_list() {
                value = single!();
                continue;
            }
            if let Some(item) = get(&value, &key)? {
                value = item;
                continue 'path;
            }
            let Some(data) = value.get("data")? else {
                break;
            };
            value = data;
            if matches!(key.as_str(), "data_preview" | "rows" | "items" | "result") {
                continue 'path;
            }
        }
        return missing(format!("在前序结果中找不到字段 {key}"));
    }
    if !(expected == "array" && value.is_list() || expected == "object" && value.is_object()) {
        if value.is_list() {
            value = single!();
        }
        if value.is_null() || value.equals("")? || value.is_object() || value.is_list() {
            return missing("没有解析出具体值".into());
        }
    }
    Ok((value, String::new()))
}

#[cfg(feature = "python")]
pub(super) fn register(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    use super::python::walk_arguments;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    #[pyfunction]
    fn reference_value<'p>(
        outputs: &Obj<'p>,
        tokens: Vec<Option<String>>,
        expected: &str,
        selected: &Obj<'p>,
    ) -> PyResult<(Obj<'p>, String)> {
        let get = |v: &Obj<'p>, key: &str| match v.cast::<PyDict>() {
            Ok(map) => map.get_item(key),
            Err(_) => Ok(None),
        };
        reference(outputs, tokens, expected, Some(selected), get)
    }
    // Like Codex approval templates, a full reference retains its type. Build a
    // fresh container at every path, including repeated rows with distinct schemas.
    #[pyfunction]
    fn resolve_argument_tree<'py>(
        value: &Obj<'py>,
        schema: &Obj<'py>,
        render: &Obj<'py>,
    ) -> PyResult<Obj<'py>> {
        let py = value.py();
        let null = py.None().into_bound(py);
        let mut result = null.clone();
        let mut parents: Vec<(Obj, Obj)> = Vec::new();
        walk_arguments(value, false, false, |path, item| {
            parents.truncate(path.len());
            let rule = match (parents.last(), path.last()) {
                (Some((parent, rule)), Some(key)) if rule.is_truthy()? => {
                    let get = intern!(py, "get");
                    if parent.is_instance_of::<PyList>() {
                        rule.call_method1(get, (intern!(py, "items"),))?
                    } else {
                        let props = rule.call_method1(get, (intern!(py, "properties"),))?;
                        if props.is_truthy()? {
                            props.call_method1(get, (key,))?
                        } else {
                            null.clone()
                        }
                    }
                }
                (None, _) => schema.clone(),
                _ => null.clone(),
            };
            let out = if item.is_instance_of::<PyDict>() {
                PyDict::new(py).into_any()
            } else if item.is_instance_of::<PyList>() {
                PyList::empty(py).into_any()
            } else if item.is_instance_of::<PyString>() && item.contains(intern!(py, "{{"))? {
                render.call1((item, &rule))?
            } else {
                item.clone()
            };
            if let (Some((parent, _)), Some(key)) = (parents.last(), path.last()) {
                if let Ok(items) = parent.cast::<PyList>() {
                    items.append(&out)?;
                } else {
                    parent.set_item(key, &out)?;
                }
            } else {
                result = out.clone();
            }
            if item.is_instance_of::<PyDict>() || item.is_instance_of::<PyList>() {
                parents.push((out, rule));
            }
            Ok(true)
        })?;
        Ok(result)
    }

    #[pyfunction]
    fn apply_reference_values<'py>(
        payload: Obj<'py>,
        replacements: &Obj<'py>,
    ) -> PyResult<Obj<'py>> {
        for entry in replacements.try_iter()? {
            let (path, value): (Vec<Obj>, Obj) = entry?.extract()?;
            let Some((key, parents)) = path.split_last() else {
                return Ok(value);
            };
            let mut target = payload.clone();
            for part in parents {
                target = target.get_item(part)?;
            }
            target.set_item(key, value)?;
        }
        Ok(payload)
    }

    // Only an admitted four-step employee chain owns local placeholders.
    // A single malformed edge keeps every original reference visible to the host.
    #[pyfunction]
    fn employee_reference_params<'py>(
        tool_id: &Obj<'py>,
        action: &Obj<'py>,
        params: &Bound<'py, PyDict>,
        validate: &Obj<'py>,
    ) -> PyResult<(Obj<'py>, Bound<'py, PyList>)> {
        use crate::schema::clone_contract;
        let py = params.py();
        let unchanged = || Ok((params.clone().into_any(), PyList::empty(py)));
        if tool_id.ne(intern!(py, "employee"))? || action.ne(intern!(py, "execute"))? {
            return unchanged();
        }
        let input = dict_field!(params, "input");
        let nested = input.cast::<PyDict>().unwrap_or(params);
        let key = intern!(py, "continuity_action");
        let authority = if nested.contains(key)? {
            nested
        } else {
            params
        };
        if dict_field!(authority, "continuity_action").ne(intern!(py, "chain"))? {
            return unchanged();
        }
        let inner = input.is_instance_of::<PyDict>() && nested.contains(intern!(py, "steps"))?;
        let items = dict_field!(if inner { nested } else { params }, "steps");
        let Ok(steps) = items.cast::<PyList>() else {
            return unchanged();
        };
        if steps.len() != 4 {
            return unchanged();
        }
        let host = clone_contract(params.as_any())?;
        let masked = if inner {
            host.get_item("input")?
        } else {
            host.clone()
        }
        .get_item("steps")?;
        let Ok(masked) = masked.cast::<PyList>() else {
            return unchanged();
        };
        let allowed = pyo3::types::PySet::empty(py)?;
        let deferred = PyList::empty(py);
        for (index, step) in steps.iter().enumerate() {
            let Ok(row) = step.cast::<PyDict>() else {
                return unchanged();
            };
            let fields = dict_field!(row, "params");
            if !fields.is_instance_of::<PyDict>() {
                return unchanged();
            }
            let id = dict_field!(row, "step_id");
            let name = if id.is_truthy()? {
                id.str()?
            } else {
                PyString::new(py, &format!("s{}", index + 1))
            };
            if allowed.contains(&name)? || validate.call1((&fields, &allowed))?.is_truthy()? {
                return unchanged();
            }
            allowed.add(name)?;
            let copy = clone_contract(&fields)?;
            if inner {
                deferred.append((("input", "steps", index, "params"), copy))?;
            } else {
                deferred.append((("steps", index, "params"), copy))?;
            }
            masked
                .get_item(index)?
                .set_item(intern!(py, "params"), PyDict::new(py))?;
        }
        Ok((host, deferred))
    }

    native_functions!(m; reference_value, resolve_argument_tree, apply_reference_values, employee_reference_params)
}
