//! Codex protocol/src/models.rs ResponseItem and ContentItem boundaries.
//! Portability inspects the original history. A text budget uses a separate view.
use crate::verification::{child, flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyFloat, PyInt, PyList, PySet, PyString},
};

fn tag(item: &Bound<'_, PyDict>, strict: bool) -> PyResult<Option<String>> {
    let Some(value) = item.get_item(intern!(item.py(), "type"))? else {
        return Ok(None);
    };
    if strict && (value.is_instance_of::<PyList>() || value.is_instance_of::<PyDict>()) {
        value.hash()?; // Match the original rejection of unhashable discriminators.
    }
    Ok((!value.is_none()).then(|| value.extract().unwrap_or_default()))
}

/// Only original, self-contained tool exchanges can move to another route.
/// Arguments and output strings are business data, never parsed as provider IDs.
#[pyfunction]
fn portable_fallback_body(body: &Bound<'_, PyDict>) -> PyResult<bool> {
    let py = body.py();
    for key in ["prompt", "conversation", "previous_response_id"] {
        if let Some(value) = body.get_item(key)? {
            if value.is_truthy()? {
                return Ok(false);
            }
        }
    }
    let Some(history) = body.get_item(intern!(py, "input"))? else {
        return Ok(true);
    };
    // Pair top-level outputs before checking the nested wire shape. Function
    // declarations may arrive in any order. Never reinterpret JSON strings.
    if let Ok(items) = history.cast::<PyList>() {
        let calls = PySet::empty(py)?;
        let mut outputs = Vec::new();
        for item in items.iter() {
            let Ok(item) = item.cast::<PyDict>() else {
                continue;
            };
            let kind = item.get_item(intern!(py, "type"))?;
            let kind = kind.as_ref().and_then(|x| x.extract::<&str>().ok());
            if let Some(name @ ("function_call" | "function_call_output")) = kind {
                let id = item
                    .get_item(intern!(py, "call_id"))?
                    .filter(|v| v.is_instance_of::<PyString>());
                if name == "function_call" {
                    if let Some(id) = id {
                        calls.add(id)?;
                    }
                } else if let Some(id) = id {
                    outputs.push(id);
                } else {
                    return Ok(false);
                }
            }
        }
        for id in outputs {
            if !calls.contains(id)? {
                return Ok(false);
            }
        }
    }
    let mut todo = vec![(history, 0)];
    let mut path = Vec::new();
    while let Some((value, depth)) = todo.pop() {
        if let Ok(items) = value.cast::<PyList>() {
            enter(&mut path, depth, value.as_ptr() as usize)?;
            todo.extend(items.iter().rev().map(|item| (item, depth + 1)));
            continue;
        }
        let Ok(item) = value.cast::<PyDict>() else {
            if value.is_none()
                || value.is_instance_of::<PyString>()
                || value.is_instance_of::<PyInt>()
                || value.is_instance_of::<PyFloat>()
            {
                continue;
            }
            return Ok(false);
        };
        enter(&mut path, depth, value.as_ptr() as usize)?;
        let start = todo.len();
        for (key, child) in item.iter() {
            let key = key.extract::<&str>().unwrap_or_default();
            let private = matches!(
                key,
                "encrypted_content"
                    | "encrypted_function_args"
                    | "file_id"
                    | "container_id"
                    | "approval_request_id"
            );
            if private && child.is_truthy()? {
                return Ok(false);
            }
            todo.push((child, depth + 1));
        }
        todo[start..].reverse();
        let kind = tag(item, true)?;
        match kind.as_deref() {
            None => {
                let role = dict_field!(item, "role");
                role.hash()?;
                let role = role.extract::<&str>().ok();
                if !matches!(role, Some("system" | "developer" | "user" | "assistant"))
                    || !item.contains(intern!(py, "content"))?
                {
                    return Ok(false);
                }
            }
            Some(
                "message"
                | "input_text"
                | "output_text"
                | "function_call"
                | "function_call_output"
                | "refusal",
            ) => {}
            _ => return Ok(false),
        }
    }
    Ok(true)
}

// Iterative traversal accepts repeated containers but not a cyclic input.
fn enter(path: &mut Vec<usize>, depth: usize, id: usize) -> PyResult<()> {
    path.truncate(depth);
    if path.contains(&id) {
        return Err(pyo3::exceptions::PyRecursionError::new_err(
            "Cyclic model input",
        ));
    }
    path.push(id);
    Ok(())
}

type Obj<'py> = Bound<'py, PyAny>;

/// Copy containers, never media or ciphertext. Walk iteratively so a nested
/// content array does not consume the Rust stack.
fn budget_view<'py>(value: &Obj<'py>) -> PyResult<Obj<'py>> {
    fn copy<'py>(
        value: &Obj<'py>,
        todo: &mut Vec<(Obj<'py>, usize, usize)>,
        depth: usize,
    ) -> PyResult<Option<Obj<'py>>> {
        let result = if let Ok(item) = value.cast::<PyDict>() {
            item.copy()?.into_any()
        } else if let Ok(items) = value.cast::<PyList>() {
            items.get_slice(0, items.len()).into_any()
        } else {
            return Ok(None);
        };
        todo.push((result.clone(), depth, value.as_ptr() as usize));
        Ok(Some(result))
    }
    let mut todo = Vec::new();
    let root = copy(value, &mut todo, 0)?.unwrap_or_else(|| value.clone());
    let mut path = Vec::new();
    while let Some((node, depth, id)) = todo.pop() {
        enter(&mut path, depth, id)?;
        if let Ok(items) = node.cast::<PyList>() {
            for (index, item) in items.iter().enumerate() {
                if let Some(child) = copy(&item, &mut todo, depth + 1)? {
                    items.set_item(index, child)?;
                }
            }
        } else if let Ok(item) = node.cast::<PyDict>() {
            let opaque = match tag(item, false)?.as_deref() {
                Some("input_image") => Some("image_url"),
                Some("input_file") => Some("file_data"),
                Some("reasoning" | "compaction") => Some("encrypted_content"),
                _ => None,
            };
            if let Some(key) = opaque {
                if item.contains(key)? {
                    item.del_item(key)?;
                }
            }
            for (key, entry) in item.iter() {
                if let Some(child) = copy(&entry, &mut todo, depth + 1)? {
                    item.set_item(key, child)?;
                }
            }
        }
    }
    Ok(root)
}

/// MiMo omits unsupported top-level history items on its own wire copy only.
#[pyfunction]
fn prepare_request_input<'py>(
    prepared: &Bound<'py, PyDict>,
    xiaomi: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let py = prepared.py();
    if xiaomi {
        if let Some(input) = prepared.get_item("input")? {
            if let Ok(items) = input.cast::<PyList>() {
                let filtered = PyList::empty(py);
                for item in items.iter() {
                    if let Ok(dict) = item.cast::<PyDict>() {
                        if matches!(
                            tag(dict, true)?.as_deref(),
                            Some("reasoning" | "compaction")
                        ) {
                            continue;
                        }
                    }
                    filtered.append(item)?;
                }
                prepared.set_item("input", filtered)?;
            }
        }
    }
    let fields = PyDict::new(py);
    for key in ["input", "instructions", "tools", "text", "prompt"] {
        if let Some(value) = prepared.get_item(key)? {
            let text = if matches!(key, "input" | "prompt") {
                budget_view(&value)?
            } else {
                value
            };
            fields.set_item(key, text)?;
        }
    }
    Ok(fields)
}

/// Admission and late settlement must agree about every other request.
#[pyfunction]
fn model_requests_unsettled(calls: &Row<'_>) -> PyResult<bool> {
    for (_, call) in calls.iter() {
        let state = match call.cast::<PyDict>() {
            Ok(row) => dict_field!(row, "state"),
            Err(_) => call.call_method1("get", ("state",))?,
        };
        state.hash()?; // Corrupt, unhashable states must still stop admission.
        if matches!(state.extract::<&str>(), Ok("reserved" | "unknown")) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// A terminal model attempt is immutable even when the same request returns
/// through both the provider stream and late receipt reconciliation.
#[pyfunction]
fn gateway_terminal(call: &Row<'_>) -> PyResult<bool> {
    let state = dict_field!(call, "state");
    state.hash()?;
    Ok(state.eq(intern!(call.py(), "completed"))? || state.eq(intern!(call.py(), "failed"))?)
}

/// Inside the existing run CAS, return None for unaccounted usage, true for
/// an already charged attempt and false for the first accounting projection.
/// The host retains the ledger write and publishes only after this CAS commits.
#[pyfunction]
fn gateway_settlement(
    metadata: &Row<'_>,
    call: &Row<'_>,
    state: &Obj<'_>,
    usage_key: &Obj<'_>,
    settled: &Obj<'_>,
    usage: &Obj<'_>,
    now: &Obj<'_>,
) -> PyResult<Option<bool>> {
    let terminal = gateway_terminal(call)?;
    if !terminal {
        let state = if settled.is_truthy()? {
            state
        } else {
            intern!(call.py(), "unknown").as_any()
        };
        let finished = now.call0()?;
        call.set_item(intern!(call.py(), "state"), state)?;
        call.set_item(intern!(call.py(), "usage_key"), usage_key)?;
        call.set_item(intern!(call.py(), "finished_at"), finished)?;
    }
    let hold = intern!(call.py(), "model_reconciliation_required");
    if settled.is_none() || usage.is_none() {
        if !terminal {
            metadata.set_item(hold, true)?;
        }
        return Ok(None);
    }
    let calls = metadata
        .as_any()
        .get_item(intern!(metadata.py(), "model_requests"))?;
    metadata.set_item(hold, model_requests_unsettled(calls.cast()?)?)?;
    Ok(Some(terminal))
}

/// A terminal reread can retain an independent review, never a fresh execution.
#[pyfunction]
fn model_response_scope(call: &Row<'_>, state: &str) -> PyResult<Option<&'static str>> {
    if state != "completed" || !text(call, "state", "completed")? {
        return Ok(None);
    }
    Ok(if text(call, "purpose", "verification")? {
        Some("verification")
    } else if text(call, "purpose", "execution")?
        && dict_field!(call, "inventory_job_id").is_truthy()?
        && flag(call, "model_identity_verified", true)?
    {
        Some("inventory")
    } else {
        None
    })
}

/// Codex retries rate limits under a deadline. XCAGI additionally distinguishes
/// a proven refusal from a potentially billable attempt and binds plan refusals
/// to the platform. Return the trusted code, zero-usage proof and retry scope.
#[pyfunction]
fn gateway_rejection(
    status: i32,
    market: bool,
    platform: bool,
    envelope: &Obj<'_>,
    codes: (&str, &str, &str, &str),
) -> PyResult<(Option<String>, bool, &'static str)> {
    let (plan, quota, context, schema) = codes;
    let definite = (400..500).contains(&status) && status != 408 && !(market && status == 409);
    let retry = if status == 429 { "any" } else { "" };
    let detail = match envelope.cast::<PyDict>() {
        Ok(row) if market => child(row, "detail")?,
        _ => None,
    };
    let Some(detail) = detail else {
        return Ok((None, definite, retry));
    };
    let value = dict_field!(&detail, "code");
    let code = value.extract::<&str>().unwrap_or_default();
    let scope = match status {
        403 if platform && code == plan && flag(&detail, "retry_safe", true)? => "portable",
        429 if code == quota => "portable",
        422 | 429 if [quota, context, schema].contains(&code) => retry,
        _ => return Ok((None, definite, retry)),
    };
    Ok((Some(code.to_owned()), definite, scope))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(gateway_terminal, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_settlement, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_rejection, m)?)?;
    m.add_function(wrap_pyfunction!(model_requests_unsettled, m)?)?;
    m.add_function(wrap_pyfunction!(model_response_scope, m)?)?;
    m.add_function(wrap_pyfunction!(portable_fallback_body, m)?)?;
    m.add_function(wrap_pyfunction!(prepare_request_input, m)?)
}
