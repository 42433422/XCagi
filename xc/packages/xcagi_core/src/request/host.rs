//! Codex protocol/src/models.rs ResponseItem and ContentItem boundaries.
//! Portability inspects the original history. A text budget uses a separate view.
use crate::model_tools::ModelToolContract;
use crate::verification::{child, flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{IntoPyDict, PyDict, PyFloat, PyInt, PyList, PyString, PyType},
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

impl super::HistoryItem for Obj<'_> {
    fn valid_scalar(&self) -> bool {
        self.is_none()
            || self.is_instance_of::<PyString>()
            || self.is_instance_of::<PyInt>()
            || self.is_instance_of::<PyFloat>()
    }

    fn enter(&self, path: &mut Vec<usize>, depth: usize) -> PyResult<()> {
        enter(path, depth, self.as_ptr() as usize)
    }
}

#[pyfunction]
pub(crate) fn portable_fallback_body(body: &Bound<'_, PyDict>) -> PyResult<bool> {
    super::portable(body.as_any())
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

#[pyfunction]
fn verify_sample(
    metadata: &Row<'_>,
    job: &str,
    expected: &str,
    body: &Obj<'_>,
    http: &Bound<'_, PyType>,
) -> PyResult<()> {
    if let Some(reason) = super::verification_scope(metadata.as_any(), job, expected, body)? {
        return Err(PyErr::from_value(http.call1(reason)?));
    }
    Ok(())
}

#[pyfunction]
fn sample_cost<'py>(
    held: &Obj<'py>,
    children: &Obj<'py>,
    reserve: &Obj<'py>,
    review: &Obj<'py>,
    verification: bool,
) -> PyResult<(Obj<'py>, Obj<'py>)> {
    super::sample_cost(held, children, reserve, review, verification)
}

#[pyfunction]
fn model_receipt_status(row: &Obj<'_>, key: &str) -> PyResult<(&'static str, bool)> {
    super::receipt_status(row, key)
}

#[pyfunction]
fn receipt_candidate<'py>(
    key: &Obj<'py>,
    call: &Obj<'py>,
    fields: &Obj<'py>,
    now: &Obj<'py>,
) -> PyResult<Option<(bool, Obj<'py>, Row<'py>)>> {
    let (Ok(key), Ok(row)) = (key.extract::<&str>(), call.cast::<PyDict>()) else {
        return Ok(None);
    };
    let Some(repair) = super::receipt_due(key, call, |at| {
        Ok(crate::review_schedule::valid_recovery_time(&at)? && at.le(now.call0()?)?)
    })?
    else {
        return Ok(None);
    };
    let endpoint = dict_field!(row, "receipt_endpoint");
    let Some(scope) = child(row, "receipt_scope")? else {
        return Ok(None);
    };
    if !endpoint.is_instance_of::<PyString>() || !endpoint.is_truthy()? {
        return Ok(None);
    }
    let frozen = PyDict::new(call.py());
    for key in fields.try_iter()? {
        let key = key?;
        let Some(value) = scope.get_item(&key)? else {
            return Ok(None);
        };
        if !value.is_instance_of::<PyString>() || !value.is_truthy()? {
            return Ok(None);
        }
        frozen.set_item(key, value)?;
    }
    Ok(Some((repair, endpoint, frozen)))
}

#[pyfunction(signature=(metadata,key,expected,now,next=None))]
fn claim_receipt<'py>(
    metadata: &Row<'py>,
    key: &str,
    expected: &Obj<'py>,
    now: &Obj<'py>,
    next: Option<&str>,
) -> PyResult<Option<Row<'py>>> {
    let Some(calls) = child(metadata, "model_requests")? else {
        return Ok(None);
    };
    let Some(call) = calls.get_item(key)? else {
        return Ok(None);
    };
    let Some(delay) = super::poll_delay(metadata.as_any(), &call, expected, next)? else {
        return Ok(None);
    };
    let row = call.cast_into::<PyDict>()?;
    if let Some(state) = next {
        row.set_item("gateway_receipt_state", state)?;
    }
    row.set_item("reconciliation_after", now.call0()?.add(delay)?)?;
    Ok(Some(row))
}

#[pyfunction]
fn original_request(
    metadata: &Row<'_>,
    id: &str,
    expected: &Obj<'_>,
    error: &Bound<'_, PyType>,
) -> PyResult<()> {
    if expected.is_none() {
        return Ok(());
    }
    let current = match child(metadata, "model_requests")? {
        Some(rows) => rows.get_item(id)?,
        None => None,
    }
    .unwrap_or_else(|| metadata.py().None().into_bound(metadata.py()));
    if !super::original_request(metadata.as_any(), &current, expected)? {
        return Err(PyErr::from_value(error.call1((
            "model_receipt_conflict",
            "Original request changed during reconciliation",
        ))?));
    }
    Ok(())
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
    let (scope, last) = sample_history(metadata, &attempt, digest, conflict)?;
    let calls = dict_field!(metadata, "model_requests");
    let sampling = PyDict::new(py);
    if let Some((id, prior)) = last {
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
    sampling.set_item("index", calls.len()? + 1)?;
    fields.set_item("sampling", sampling)?;
    Ok(fields)
}

type History<'py> = (Obj<'py>, Option<(String, Row<'py>)>);
fn sample_history<'py>(
    metadata: &Row<'py>,
    attempt: &Obj<'py>,
    digest: &Obj<'py>,
    conflict: impl Fn() -> PyResult<PyErr>,
) -> PyResult<History<'py>> {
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
    let mut history = super::SamplingChain::new();
    for (id, row) in calls.iter() {
        let row = row.cast::<PyDict>()?;
        let Some(sampling) = row.get_item("sampling")? else {
            continue;
        };
        let Ok(sampling) = sampling.cast::<PyDict>() else {
            return Err(conflict()?);
        };
        if !dict_field!(sampling, "scope").eq(&scope)? || !text(row, "state", "completed")? {
            continue;
        }
        let index = dict_field!(sampling, "index");
        let parent = match sampling.get_item("parent")? {
            None => None,
            Some(value) => match value.extract::<String>() {
                Ok(s) => Some(s),
                Err(_) => return Err(conflict()?),
            },
        };
        if !index.is_exact_instance_of::<PyInt>()
            || !history.record(
                index.extract().unwrap_or_default(),
                id.extract().unwrap_or_default(),
                parent,
                sampling.clone(),
            )
        {
            return Err(conflict()?);
        }
    }
    let Ok(last) = history.latest(calls.len()) else {
        return Err(conflict()?);
    };
    Ok((scope, last))
}

/// Consume one approved proposal in the existing task CAS. Never dispatch
/// business work inside this callback, which SQL may retry. The immutable
/// request remains intact even when a later tool execution is interrupted.
#[pyfunction]
fn claim_model_tool<'py>(
    metadata: &Row<'py>,
    wire: &Obj<'py>,
    name: &str,
    arguments: &Obj<'py>,
    digest: &Obj<'py>,
    error: &Bound<'py, PyType>,
) -> PyResult<()> {
    use crate::context::View;
    let deny = || {
        error
            .call1((
                "model_tool_not_admitted",
                "工具调用与本轮模型提议不一致或已领取，请核对原始回执",
            ))
            .map(PyErr::from_value)
    };
    let Some(attempt) = metadata.get_item("runtime_attempt")? else {
        // Direct host sessions do not originate in a model turn.
        let history = dict_field!(metadata, "model_requests");
        if wire.field("callId")?.truthy()?
            || (history.is_truthy()?
                && history.cast::<PyDict>()?.iter().any(|(_, r)| {
                    !r.cast::<PyDict>()
                        .is_ok_and(|row| matches!(row.contains("sampling"), Ok(false)))
                }))
        {
            return Err(deny()?);
        }
        return Ok(());
    };
    let thread = dict_field!(metadata, "thread_id");
    let turn = attempt.field("turn_id")?;
    let Some(id) = super::dispatch_id(
        wire,
        thread.string().unwrap_or_default(),
        turn.string().unwrap_or_default(),
    )?
    else {
        return Err(deny()?);
    };
    if model_unsettled(metadata, true)? {
        return Err(deny()?);
    }
    let (_, Some((request, prior))) = sample_history(metadata, &attempt, digest, deny)? else {
        return Err(deny()?);
    };
    let key = digest.call1(([id],))?;
    let grants = dict_field!(prior, "mcp");
    let Some(grant) = grants
        .cast::<PyDict>()
        .ok()
        .map(|g| g.get_item(&key))
        .transpose()?
        .flatten()
    else {
        return Err(deny()?);
    };
    let Ok([proof, item]) = grant.extract::<[String; 2]>() else {
        return Err(deny()?);
    };
    let actual = digest.call1(((name, digest.call1((arguments,))?),))?;
    if !actual.eq(proof)?
        || (!item.is_empty() && !digest.call1((wire.field("itemId")?,))?.eq(item)?)
    {
        return Err(deny()?);
    }
    let claims = match metadata.get_item("model_tool_claims")? {
        Some(row) => match row.cast_into::<PyDict>() {
            Ok(dict) => dict,
            Err(_) => return Err(deny()?),
        },
        None => PyDict::new(metadata.py()),
    };
    let claims = match claims.get_item(&request)? {
        Some(row) => match row.cast_into::<PyDict>() {
            Ok(dict) => dict,
            Err(_) => return Err(deny()?),
        },
        None => {
            let claims = PyDict::new(metadata.py());
            metadata.set_item(
                "model_tool_claims",
                [(&request, &claims)].into_py_dict(metadata.py())?,
            )?;
            claims
        }
    };
    if claims.contains(&key)? {
        return Err(deny()?);
    }
    claims.set_item(key, true)
}

/// Evaluate on the locked ledger, before the host reserves wallet units.
/// Keep Python's unbounded monetary values opaque to this count-only policy.
#[pyfunction]
fn reserve_sample<'py>(
    metadata: &Row<'py>,
    limits: (Obj<'py>, usize),
    verification: bool,
    review_reserve: &Obj<'py>,
    http: &Bound<'py, PyType>,
    exhausted: &Bound<'py, PyType>,
) -> PyResult<Obj<'py>> {
    use super::SamplingStop::*;
    let used = dict_field!(metadata, "model_requests").len()?;
    let reject = |stop| -> PyResult<PyErr> {
        let (code, message) = match stop {
            Invalid => (409, "Task model-call limit is invalid"),
            Exhausted(maximum) => return Ok(PyErr::from_value(exhausted.call1((maximum, used))?)),
            ReviewExhausted => (429, "Independent verification call budget is exhausted"),
            Reserved => (
                429,
                "Remaining model calls are reserved for independent verification",
            ),
        };
        Ok(PyErr::from_value(http.call1((code, message))?))
    };
    let (configured, ceiling) = limits;
    if !configured.is_exact_instance_of::<PyInt>() {
        return Err(reject(Invalid)?);
    }
    let available =
        match super::sampling_limit(configured.extract().unwrap_or_default(), ceiling, used) {
            Ok(n) => n,
            Err(reason) => return Err(reject(reason)?),
        };
    let (calls, cost): (Obj<'_>, Obj<'_>) = review_reserve.call1((metadata,))?.extract()?;
    let promised = verification && dict_field!(metadata, "verification_budget").is_truthy()?;
    if let Err(reason) = super::protect_review(
        available,
        calls.extract().unwrap_or(usize::MAX),
        verification,
        promised,
    ) {
        return Err(reject(reason)?);
    }
    Ok(cost)
}

/// Retain read-only responses and bind execution arguments at settlement.
/// Keep the existing positional API for installed hosts. A terminal reread
/// may fill missing evidence, never replace the original payload or digest.
#[expect(
    clippy::too_many_arguments,
    reason = "append-only Python settlement ABI"
)]
#[pyfunction(signature=(call,state,verification,inventory,digest,error,execution=None,arguments_digest=None))]
fn retain_model_response(
    call: &Row<'_>,
    state: &str,
    verification: &Obj<'_>,
    inventory: &Obj<'_>,
    digest: &Obj<'_>,
    error: &Bound<'_, PyType>,
    execution: Option<&Obj<'_>>,
    arguments_digest: Option<&Obj<'_>>,
) -> PyResult<()> {
    if state != "completed" || !text(call, "state", "completed")? {
        return Ok(());
    }
    if let (Some(response), Some(batch)) = (execution, call.get_item("sampling")?) {
        use crate::context::View;
        let grants = PyDict::new(call.py());
        let ids = super::ToolBatch::issue(
            response,
            |key| digest.call1((key,))?.extract(),
            |token, name, item| {
                if let Some(hash) = arguments_digest {
                    let args = hash.call1((item.field("arguments")?,))?;
                    let proof = digest.call1(((name, args),))?.extract::<String>()?;
                    let id = item.field("id")?;
                    let identity = if id.truthy()? {
                        digest.call1((id,))?.extract()?
                    } else {
                        String::new()
                    };
                    grants.set_item(token, [proof, identity])?;
                }
                Ok(())
            },
        )?;
        if !grants.is_empty() {
            batch.set_item("mcp", grants)?;
        }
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

/// A transport code is diagnostic only. Only a host detail from a 422
/// TurnError can supply qualification facts, never a provider error.
#[pyfunction]
fn gateway_diagnostic(
    envelope: &Obj<'_>,
    qualification: bool,
) -> PyResult<Option<(String, Vec<&'static str>)>> {
    use crate::context::View;
    if !qualification {
        for key in ["error", "detail"] {
            let value = envelope.field(key)?.field("code")?;
            if let Some(code) = value.string().filter(|s| {
                (1..=96).contains(&s.len())
                    && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
            }) {
                return Ok(Some((code.into(), vec![])));
            }
        }
        return Ok(None);
    }
    let detail = envelope.field("detail")?;
    let value = detail.field("code")?;
    match value.string() {
        Some(code @ "qualification_host_changed") => Ok(Some((code.into(), vec![]))),
        Some(code @ "model_capability_unverified") => {
            let mut required = std::collections::BTreeSet::new();
            for item in detail.field("required")?.list().into_iter().flatten() {
                if let Some(name) = ["context", "schema", "tools", "vision"]
                    .into_iter()
                    .find(|&s| item.string() == Some(s))
                {
                    required.insert(name);
                }
            }
            Ok(Some((code.into(), required.into_iter().collect())))
        }
        _ => Ok(None),
    }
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

/// Codex thread_processor::collect_resume_override_mismatches compares an
/// active snapshot with caller overrides. XCAGI rejects mismatches before
/// looking up a receipt, even for a previously completed turn.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn runtime_request_contract<'py>(
    payload: &Row<'py>,
    meta: &Obj<'py>,
    task_id: &Obj<'py>,
    instructions: &str,
    completion: &str,
    mode: &str,
    actions: &Obj<'py>,
    flags: (bool, bool, bool, bool),
    digest: &Obj<'py>,
    error: &Bound<'py, PyType>,
) -> PyResult<Row<'py>> {
    use crate::{context::View, memory_graph::object};
    let (paused, queued, management, gated) = flags;
    let history = digest.call1((payload.get_item("history")?,))?;
    let task = if meta.is_none() {
        task_id.clone()
    } else {
        let deny = |code: &str, msg: &str| Err(PyErr::from_value(error.call1((code, msg))?));
        let stored = meta.field("runtime_task_id")?;
        if !task_id.is_none() && task_id.ne(&stored)? {
            return deny("request_conflict", "原运行任务的宿主任务标识不能改变");
        }
        if !stored.is_none() && meta.field("task_context")?.field("task_id")?.ne(&stored)? {
            return deny("request_conflict", "原运行任务的任务绑定已改变");
        }
        if !gated && meta.field("runtime_gate_required")?.is_truthy()? {
            return deny("gate_required", "原任务的员工工具检查不可省略");
        }
        if meta.field("runtime_instruction_digest")?.ne(instructions)? {
            return deny("runtime_changed", "原任务的运行指令不能改变");
        }
        if meta.field("runtime_completion_mode")?.ne(completion)? {
            return deny("runtime_changed", "原任务的完成判定不能改变");
        }
        if match meta.get("runtime_execution_mode")? {
            Some(saved) => saved.ne(mode)?,
            None => mode != "execute",
        } {
            return deny("runtime_changed", "原任务的执行模式不能改变");
        }
        if actions.ne(meta.field("runtime_allowed_actions")?)? {
            return deny("owner_changed", "原任务的工具授权范围不能改变");
        }
        stored
    };
    let request = object!(payload.py(), payload; task, answer_to_waiting_input;
        input:payload.get_item("input_data")?, completion_mode:completion,
        instructions:instructions, allowed_actions:actions, start_paused:paused,
        start_queued:queued, history:history, task_id:task);
    if management || meta.field("management_dispatch_sha256")?.is_truthy()? {
        request.set_item("management_dispatch", true)?;
    }
    Ok(request)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add(
        "RESPONSES_TERMINAL_STATES",
        pyo3::types::PyFrozenSet::new(m.py(), super::TERMINAL_STATES)?,
    )?;
    m.add("MODEL_CALL_LIMIT", super::MODEL_CALL_LIMIT)?;
    native_functions!(m;
        super::model_wait_seconds, super::model_gate_limits, super::model_rate_limits,
        super::remediation_budget, verify_sample, sample_cost, model_receipt_status,
        receipt_candidate, claim_receipt, original_request, reserve_sample, claim_model_tool,
        admit_sampling, gateway_completion, normal_finish_reason, termination_reason,
        completion_is_incomplete, required_model_capabilities, gateway_terminal,
        gateway_settlement, gateway_rejection, gateway_diagnostic, model_unsettled,
        model_requests_unsettled, retain_model_response, portable_fallback_body,
        prepare_request_input, prepare_provider_request, runtime_request_contract,
    )
}
