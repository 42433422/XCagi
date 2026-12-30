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
    use crate::schema::clone_contract;
    use pyo3::exceptions::PyValueError;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    fn get<'p>(v: &Obj<'p>, key: &str) -> PyResult<Option<Obj<'p>>> {
        match v.cast::<PyDict>() {
            Ok(map) => map.get_item(key),
            Err(_) => Ok(None),
        }
    }
    #[pyfunction]
    fn reference_value<'p>(
        outputs: &Obj<'p>,
        tokens: Vec<Option<String>>,
        expected: &str,
        selected: &Obj<'p>,
    ) -> PyResult<(Obj<'p>, String)> {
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
        resolve_tree(value, schema, |item, rule| render.call1((item, rule)))
    }

    fn resolve_tree<'py>(
        value: &Obj<'py>,
        schema: &Obj<'py>,
        render: impl Fn(&Obj<'py>, &Obj<'py>) -> PyResult<Obj<'py>>,
    ) -> PyResult<Obj<'py>> {
        let py = value.py();
        let null = py.None().into_bound(py);
        let mut result = null.clone();
        let mut parents: Vec<(Obj, Obj)> = Vec::new();
        walk_arguments(value, false, false, |path, item| {
            parents.truncate(path.len());
            let rule = match (parents.last(), path.last()) {
                (Some((parent, rule)), Some(key)) if rule.is_truthy()? => {
                    let attr = intern!(py, "get");
                    if parent.is_instance_of::<PyList>() {
                        rule.call_method1(attr, (intern!(py, "items"),))?
                    } else {
                        let props = rule.call_method1(attr, (intern!(py, "properties"),))?;
                        if props.is_truthy()? {
                            props.call_method1(attr, (key,))?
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
                render(item, &rule)?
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

    // Preserve the host Unicode tables. Only a whole placeholder is typed;
    // one failed lookup must discard all partial replacements in this string.
    fn substitute<'p>(
        text: &Obj<'p>,
        split: &Obj<'p>,
        mut resolve: impl FnMut(&Obj<'p>, bool) -> PyResult<Option<Obj<'p>>>,
    ) -> PyResult<Obj<'p>> {
        let py = text.py();
        let parts = split.call1((text,))?.cast_into::<PyList>()?;
        let strip = intern!(py, "strip");
        let full = parts.len() == 3
            && !parts.get_item(0)?.call_method0(strip)?.is_truthy()?
            && !parts.get_item(2)?.call_method0(strip)?.is_truthy()?;
        for i in (1..parts.len()).step_by(2) {
            let Some(v) = resolve(&parts.get_item(i)?, full)? else {
                return Ok(text.clone());
            };
            if full {
                return Ok(v);
            }
            parts.set_item(i, v.str()?)?;
        }
        intern!(py, "").call_method1(intern!(py, "join"), (parts,))
    }

    #[pyfunction]
    fn select_reference<'p>(
        text: &Obj<'p>,
        path: &Obj<'p>,
        selected: &Obj<'p>,
        split: &Obj<'p>,
    ) -> PyResult<(Obj<'p>, bool)> {
        let py = text.py();
        let strip = intern!(py, "strip");
        let key = path.call_method0(strip)?;
        let mut found = false;
        let out = substitute(text, split, |raw, full| {
            if raw.call_method0(strip)?.eq(&key)? {
                found = true;
                let out = if full {
                    clone_contract(selected)?
                } else {
                    selected.clone()
                };
                Ok(Some(out))
            } else {
                let prefix = intern!(py, "{{").as_any().add(raw)?;
                Ok(Some(prefix.add(intern!(py, "}}"))?))
            }
        })?;
        Ok((out, found))
    }

    fn tokens(path: &Obj<'_>, tokenize: &Obj<'_>, limit: usize) -> PyResult<Vec<Option<String>>> {
        let key = path.call_method0(intern!(path.py(), "strip"))?;
        super::reference_tokens(tokenize.call1((key,))?.extract()?, limit)
            .map_err(PyValueError::new_err)
    }

    fn independent<'p>(v: Obj<'p>) -> PyResult<Obj<'p>> {
        if v.is_instance_of::<PyList>() || v.is_instance_of::<PyDict>() {
            clone_contract(&v)
        } else {
            Ok(v)
        }
    }

    #[pyfunction]
    fn render_references<'p>(
        value: &Obj<'p>,
        schema: &Obj<'p>,
        outputs: &Obj<'p>,
        syntax: (Obj<'p>, Obj<'p>, usize),
        reject: &Obj<'p>,
    ) -> PyResult<Obj<'p>> {
        let py = value.py();
        let (split, tokenize, limit) = syntax;
        resolve_tree(value, schema, |text, rule| {
            substitute(text, &split, |raw, full| {
                let mut expected = intern!(py, "").clone();
                if full && rule.is_truthy()? {
                    let kind = rule.call_method1(intern!(py, "get"), (intern!(py, "type"),))?;
                    if kind.is_truthy()? {
                        expected = kind.str()?;
                    }
                }
                let parsed = match tokens(raw, &tokenize, limit) {
                    Ok(v) => v,
                    Err(e) if e.is_instance_of::<PyValueError>(py) => {
                        reject.call1((raw, rule, e.value(py).str()?, py.None(), true))?;
                        return Ok(None);
                    }
                    Err(e) => return Err(e),
                };
                let (v, reason) = reference(outputs, parsed, expected.extract()?, None, get)?;
                if reason.is_empty() {
                    return independent(v).map(Some);
                }
                reject.call1((raw, rule, reason, v, false))?;
                Ok(None)
            })
        })
    }

    #[pyfunction]
    fn reference_projections<'p>(
        outputs: &Obj<'p>,
        path: &Obj<'p>,
        expected: &str,
        rows: &Bound<'p, PyList>,
        tokenize: &Obj<'p>,
        limit: usize,
    ) -> PyResult<Vec<Obj<'p>>> {
        let parsed = tokens(path, tokenize, limit)?;
        let mut values = Vec::with_capacity(rows.len().min(20));
        for row in rows.iter().take(20) {
            let (v, reason) = reference_value(outputs, parsed.clone(), expected, &row)?;
            if !reason.is_empty() {
                return Ok(Vec::new());
            }
            values.push(independent(v)?);
        }
        Ok(values)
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

    native_functions!(m; reference_value, resolve_argument_tree, apply_reference_values, employee_reference_params, render_references, select_reference, reference_projections)
}
