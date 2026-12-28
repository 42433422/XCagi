//! Codex protocol/src/models.rs ResponseItem and ContentItem boundaries.
//! Portability inspects the original history. A text budget uses a separate view.
use crate::model_tools::ModelToolContract;
use crate::verification::{child, flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{IntoPyDict, PyDict, PyFloat, PyInt, PyList, PySet, PyString, PyType},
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
pub(crate) fn portable_fallback_body(body: &Bound<'_, PyDict>) -> PyResult<bool> {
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

/// Codex codex-api/src/common.rs::ResponsesApiRequest and TextControls.
/// Preserve the CLI's field order. Trace metadata never authorizes routing,
/// storage, or retries. Check the installed API schema without copying its keys.
#[pyfunction]
fn prepare_provider_request<'py>(
    value: &Obj<'py>,
    route: (&str, Obj<'py>, bool, bool),
    fields: &Row<'_>,
    tools: &ModelToolContract,
    encode_schema: &Obj<'_>,
    http: &Bound<'_, PyType>,
) -> PyResult<(Row<'py>, Row<'py>)> {
    let (model, capacity, xiaomi, litellm) = route;
    let py = value.py();
    let reject = |status: u16, reason: &str| Err(PyErr::from_value(http.call1((status, reason))?));
    let pinned = || reject(409, "The model route is pinned to this task");
    let Ok(source) = value.cast::<PyDict>() else {
        return pinned();
    };
    if let Some(requested) = source.get_item(intern!(py, "model"))? {
        if requested.ne(model)? {
            return pinned();
        }
    }
    let body = source.copy()?;
    if body.contains("client_metadata")? {
        body.del_item("client_metadata")?;
    }
    for (key, _) in body.iter() {
        if !fields.contains(&key)? && key.ne("stream")? {
            return reject(
                400,
                "Unsupported Responses fields or provider routing controls",
            );
        }
    }
    for name in ["background", "conversation", "previous_response_id"] {
        if let Some(v) = body.get_item(name)? {
            if v.is_truthy()? {
                return reject(400, "Remote conversation storage is not enabled");
            }
        }
    }
    let maximum = body.call_method1(intern!(py, "setdefault"), ("max_output_tokens", &capacity))?;
    body.set_item("model", model)?;
    if xiaomi && model.starts_with("mimo-") {
        mimo_schema(&body, encode_schema, http)?;
    }
    let declarations = body
        .get_item("tools")?
        .unwrap_or_else(|| PyList::empty(py).into_any());
    let selected = tools.select(&declarations, http)?;
    if !maximum.is_exact_instance_of::<PyInt>() || maximum.le(0)? || maximum.gt(&capacity)? {
        return reject(400, "Requested output exceeds the qualified model capacity");
    }
    body.set_item("store", false)?;
    body.set_item("tools", selected)?;
    if litellm {
        body.set_item("num_retries", 0)?;
        body.set_item("disable_fallbacks", true)?;
    }
    let budget = prepare_request_input(&body, xiaomi)?;
    Ok((body, budget))
}

/// MiMo accepts a JSON object. Keep the full requested schema in the prompt,
/// never mutate the original schema or change validation of host proposals.
fn mimo_schema(body: &Row<'_>, encode: &Obj<'_>, http: &Bound<'_, PyType>) -> PyResult<()> {
    let Some(options) = child(body, "text")? else {
        return Ok(());
    };
    let Some(format) = child(&options, "format")? else {
        return Ok(());
    };
    if !text(&format, "type", "json_schema")? {
        return Ok(());
    }
    let mut prompt = dict_field!(body, "instructions");
    if !prompt.is_truthy()? {
        prompt = intern!(body.py(), "").clone().into_any();
    }
    let schema = dict_field!(&format, "schema");
    if !prompt.is_instance_of::<PyString>()
        || !schema.is_instance_of::<PyDict>()
        || !text(schema.cast()?, "type", "object")?
    {
        return Err(PyErr::from_value(http.call1((
            400,
            "MiMo structured output requires an object schema",
        ))?));
    }
    let options = options.copy()?;
    options.set_item("format", [("type", "json_object")].into_py_dict(body.py())?)?;
    body.set_item("text", options)?;
    let prompt = prompt.add("\n\nReturn only a JSON object conforming to this JSON Schema:\n")?;
    body.set_item("instructions", prompt.add(encode.call1((schema,))?)?)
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
    unsettled(calls, true)
}

// Historical read projections tolerate non-record entries. Grant and
// execution boundaries must continue to surface corrupt request rows.
#[pyfunction(signature=(metadata, *, strict=true))]
pub(crate) fn model_unsettled(metadata: &Row<'_>, strict: bool) -> PyResult<bool> {
    if dict_field!(metadata, "model_reconciliation_required").is_truthy()? {
        return Ok(true);
    }
    let calls = dict_field!(metadata, "model_requests");
    Ok(calls.is_truthy()? && unsettled(calls.cast()?, strict)?)
}

fn unsettled(calls: &Row<'_>, strict: bool) -> PyResult<bool> {
    for (_, call) in calls.iter() {
        let state = match call.cast::<PyDict>() {
            Ok(row) => dict_field!(row, "state"),
            Err(_) if !strict => continue,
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
pub(crate) fn gateway_terminal(call: &Row<'_>) -> PyResult<bool> {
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
    let action = super::settlement(terminal, !settled.is_none(), !usage.is_none());
    if action == super::Accounting::Pending {
        if !terminal {
            metadata.set_item(hold, true)?;
        }
        return Ok(None);
    }
    let calls = metadata
        .as_any()
        .get_item(intern!(metadata.py(), "model_requests"))?;
    metadata.set_item(hold, model_requests_unsettled(calls.cast()?)?)?;
    Ok(Some(action == super::Accounting::AlreadyPosted))
}

/// Inside the existing run CAS, before either the wallet or the network.
/// Use the admitted host attempt because MCP may beat the turn/start ACK.
/// Failed routes do not consume a tool batch. JSON object order is irrelevant.
#[pyfunction]
fn admit_sampling<'py>(
    metadata: &Row<'py>,
    body: &Obj<'py>,
    digest: &Obj<'py>,
    http: &Bound<'py, PyType>,
) -> PyResult<Row<'py>> {
    let py = metadata.py();
    let fields = PyDict::new(py);
    let Some(attempt) = metadata.get_item("runtime_attempt")? else {
        return Ok(fields);
    };
    let conflict = || {
        http.call1((409, "Model continuation requires the original tool results"))
            .map(PyErr::from_value)
    };
    let Ok(attempt) = attempt.cast::<PyDict>() else {
        return Err(conflict()?);
    };
    let generation = dict_field!(attempt, "generation");
    let host = dict_field!(attempt, "host_attempt");
    let thread = dict_field!(metadata, "thread_id");
    if !generation.is_exact_instance_of::<PyInt>()
        || !generation.gt(0)?
        || !dict_field!(metadata, "generation").is_exact_instance_of::<PyInt>()
        || !generation.eq(dict_field!(metadata, "generation"))?
        || !host.is_exact_instance_of::<PyInt>()
        || !host.gt(0)?
        || thread
            .extract::<&str>()
            .unwrap_or_default()
            .trim()
            .is_empty()
    {
        return Err(conflict()?);
    }
    let scope = digest.call1(((thread, generation, host),))?;
    let requests = dict_field!(metadata, "model_requests");
    let calls = requests.cast::<PyDict>()?;
    let mut previous = None;
    let mut highest = 0;
    let mut seen = std::collections::HashSet::new();
    for (id, row) in calls.iter() {
        let row = row.cast::<PyDict>()?;
        let Some(sampling) = row.get_item("sampling")? else {
            continue;
        };
        let sampling = sampling.cast::<PyDict>()?;
        if !dict_field!(sampling, "scope").eq(&scope)? || !text(row, "state", "completed")? {
            continue;
        }
        let index = dict_field!(sampling, "index")
            .extract::<usize>()
            .unwrap_or_default();
        if index == 0 || index > calls.len() || !seen.insert(index) {
            return Err(conflict()?);
        }
        if index > highest {
            highest = index;
            previous = Some((id, sampling.clone()));
        }
    }
    let sampling = PyDict::new(py);
    if let Some((id, prior)) = previous {
        let Ok(ids) = dict_field!(&prior, "pending").extract::<Vec<[String; 2]>>() else {
            return Err(conflict()?);
        };
        if !super::ToolBatch(ids).ready(&crate::context::View::field(body, "input")?, |key| {
            digest.call1((key,))?.extract()
        })? {
            return Err(conflict()?);
        }
        sampling.set_item("parent", id)?;
    }
    sampling.set_item("scope", scope)?;
    sampling.set_item("index", calls.len() + 1)?;
    fields.set_item("sampling", sampling)?;
    Ok(fields)
}

/// Retain only authorized, completed read-only responses. A terminal reread
/// may fill missing evidence, never replace the original payload or digest.
#[pyfunction(signature=(call,state,verification,inventory,digest,error,execution=None))]
fn retain_model_response(
    call: &Row<'_>,
    state: &str,
    verification: &Obj<'_>,
    inventory: &Obj<'_>,
    digest: &Obj<'_>,
    error: &Bound<'_, PyType>,
    execution: Option<&Obj<'_>>,
) -> PyResult<()> {
    if state != "completed" || !text(call, "state", "completed")? {
        return Ok(());
    }
    if let (Some(response), Some(batch)) = (execution, call.get_item("sampling")?) {
        let ids = super::ToolBatch::settled(response, |key| digest.call1((key,))?.extract())?;
        batch.set_item("pending", ids.0)?;
    }
    let (key, proof, response) = if text(call, "purpose", "verification")? {
        (
            "verification_response",
            "verification_response_digest",
            verification,
        )
    } else if text(call, "purpose", "execution")?
        && dict_field!(call, "inventory_job_id").is_truthy()?
        && flag(call, "model_identity_verified", true)?
    {
        ("inventory_response", "inventory_response_digest", inventory)
    } else {
        return Ok(());
    };
    if response.is_none() {
        return Ok(());
    }
    let hash = digest.call1((response,))?;
    let recorded = call.get_item(proof)?;
    let original = call.get_item(key)?;
    if matches!(&recorded, Some(v) if !v.eq(&hash)?)
        || matches!(&original, Some(v) if !digest.call1((v,))?.eq(&hash)?)
    {
        return Err(PyErr::from_value(error.call1((
            format!("{key}_conflict"),
            "A settled independent review response cannot change",
        ))?));
    }
    if original.is_none() {
        call.set_item(key, response)?;
    }
    if recorded.is_none() {
        call.set_item(proof, hash)?;
    }
    Ok(())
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
    let detail = match envelope.cast::<PyDict>() {
        Ok(row) if market => child(row, "detail")?,
        _ => None,
    };
    let Some(detail) = detail else {
        let (_, definite, retry) = super::rejected(status, market, platform, "", false, codes);
        return Ok((None, definite, retry));
    };
    let value = dict_field!(&detail, "code");
    let code = value.extract::<&str>().unwrap_or_default();
    let safe = status == 403 && platform && code == codes.0 && flag(&detail, "retry_safe", true)?;
    let (code, definite, retry) = super::rejected(status, market, platform, code, safe, codes);
    Ok((code.map(str::to_owned), definite, retry))
}

#[pyfunction]
fn normal_finish_reason(value: &Obj<'_>) -> bool {
    super::normal_finish(value.extract::<&str>().ok())
}
#[pyfunction]
fn termination_reason(response: &Obj<'_>) -> PyResult<&'static str> {
    super::termination(response)
}
#[pyfunction]
fn completion_is_incomplete(response: &Obj<'_>) -> PyResult<bool> {
    super::incomplete(response)
}
#[pyfunction]
fn required_model_capabilities<'py>(body: &Obj<'py>) -> PyResult<Bound<'py, pyo3::types::PyTuple>> {
    pyo3::types::PyTuple::new(body.py(), super::capabilities(body)?)
}
#[pyfunction]
fn gateway_completion(response: &Obj<'_>) -> PyResult<Option<super::Failure>> {
    super::completion(response)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add(
        "MODEL_TERMINAL_STATES",
        pyo3::types::PyFrozenSet::new(m.py(), super::TERMINAL_STATES)?,
    )?;
    m.add_function(wrap_pyfunction!(admit_sampling, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_completion, m)?)?;
    m.add_function(wrap_pyfunction!(normal_finish_reason, m)?)?;
    m.add_function(wrap_pyfunction!(termination_reason, m)?)?;
    m.add_function(wrap_pyfunction!(completion_is_incomplete, m)?)?;
    m.add_function(wrap_pyfunction!(required_model_capabilities, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_terminal, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_settlement, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_rejection, m)?)?;
    m.add_function(wrap_pyfunction!(model_unsettled, m)?)?;
    m.add_function(wrap_pyfunction!(model_requests_unsettled, m)?)?;
    m.add_function(wrap_pyfunction!(retain_model_response, m)?)?;
    m.add_function(wrap_pyfunction!(portable_fallback_body, m)?)?;
    m.add_function(wrap_pyfunction!(prepare_request_input, m)?)?;
    m.add_function(wrap_pyfunction!(prepare_provider_request, m)?)
}
