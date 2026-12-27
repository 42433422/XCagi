//! Codex codex-api/src/sse/responses.rs processes typed Responses events.
//! XCAGI must admit the provider identity before any output and release tools
//! only after checking their final snapshot, billing and renewed authorization.
use crate::stream::delta_channel;
use crate::verification::Row;
use pyo3::exceptions::PyValueError;
use pyo3::{
    intern,
    prelude::*,
    types::{PyBytes, PyDict, PyInt, PyList, PyString, PyTuple, PyType},
};

type Progress = (&'static str, Py<PyString>);
type Batch = (Vec<Py<PyBytes>>, Vec<Progress>);

/// The first frame selects strict ordering or an unnumbered stream. MiMo can
/// start numbering late and omit or reset numbers on tool and terminal frames.
#[derive(Default)]
#[pyclass(module = "xcagi_core")]
struct EventSequence {
    #[pyo3(get)]
    phase: &'static str,
    #[pyo3(get)]
    frame: usize,
    identified: bool,
    holding: bool,
    verified: bool,
    held_bytes: usize,
    frames: Vec<Py<PyBytes>>,
    progress: Vec<Progress>,
    mimo: bool,
    unnumbered: bool,
    last: Option<(Py<PyAny>, Py<PyAny>)>,
}

#[pymethods]
impl EventSequence {
    #[new]
    fn new(vendor: &str) -> Self {
        Self {
            phase: "first_event",
            mimo: vendor == "xiaomi",
            ..Self::default()
        }
    }

    fn reading(&mut self) {
        self.phase = if self.frame == 0 {
            "first_event"
        } else {
            "stream_idle"
        };
    }

    /// Neither a comment with a retained SSE ID nor a duplicate renews the idle deadline.
    fn receive<'py>(
        &mut self,
        event: &Bound<'py, PyAny>,
        limit: usize,
        decode: &Bound<'py, PyAny>,
        digest: &Bound<'py, PyAny>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<Option<Row<'py>>> {
        let py = event.py();
        let data = event.getattr(intern!(py, "data"))?;
        if !data.is_truthy()?
            && event.getattr("event")?.eq("message")?
            && (event.getattr("id")?.is_truthy()? || !event.getattr("retry")?.is_none())
        {
            return Ok(None);
        }
        self.frame += 1;
        self.phase = "event_shape";
        if data.extract::<&str>()?.len() > limit {
            return Err(PyErr::from_value(error.call1((
                "model_event_too_large",
                "Model event exceeded its byte budget",
            ))?));
        }
        let payload = decode
            .call1((data,))?
            .cast_into::<PyDict>()
            .map_err(|_| PyValueError::new_err("Invalid model event"))?;
        if !self.accept(&payload, digest, error)? {
            return Ok(None);
        }
        self.phase = "event_identity";
        Ok(Some(payload))
    }

    /// The host calls this only after its awaited SQL identity check succeeds.
    fn stage_event(
        &mut self,
        payload: &Row<'_>,
        kind: &Bound<'_, PyAny>,
        validate: &Bound<'_, PyAny>,
        reject_custom: &Bound<'_, PyAny>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<(Option<&'static str>, bool, bool)> {
        let py = payload.py();
        self.identified |= payload.contains(intern!(py, "response"))?;
        if !self.identified {
            return Err(PyErr::from_value(error.call1((
                "model_identity_missing",
                "Gateway streamed output before its model identity",
            ))?));
        }
        kind.hash()?;
        let name = kind.str()?;
        let kind = name.to_str()?;
        let done = kind == "response.output_item.done";
        let tool = if done || kind == "response.output_item.added" {
            self.phase = "delta_item";
            let item = dict_field!(payload, "item");
            validate.call1((&item,))?;
            dict_field!(item.cast::<PyDict>()?, "type").eq("function_call")?
        } else {
            false
        };
        if kind.starts_with("response.custom_tool_call_input.") {
            return Err(PyErr::from_value(reject_custom.call0()?));
        }
        let channel = self.stage(kind, tool, &dict_field!(payload, "delta"));
        let terminal = matches!(
            kind,
            "response.completed" | "response.failed" | "response.incomplete"
        );
        Ok((channel, terminal, done))
    }

    fn finish(
        &mut self,
        kind: &str,
        response: &Row<'_>,
        validate: &Bound<'_, PyAny>,
        tools: &Bound<'_, PyAny>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<()> {
        self.phase = "terminal_output";
        validate.call1((response,))?;
        let status = dict_field!(response, "status");
        if !status
            .str()?
            .eq(kind.strip_prefix("response.").unwrap_or_default())
        {
            return Err(PyErr::from_value(error.call1((
                "model_terminal_state_invalid",
                "Gateway terminal event does not match its response state",
            ))?));
        }
        if status.eq("completed")? {
            self.verify_tools(response, tools)?;
        }
        self.phase = "settlement";
        Ok(())
    }

    // Reuse the original byte frames and Unicode pieces. No re-encoding at release.
    fn stage(&mut self, kind: &str, tool: bool, delta: &Bound<'_, PyAny>) -> Option<&'static str> {
        self.verified = false;
        self.holding |= tool || kind.starts_with("response.function_call_arguments.");
        let channel = delta_channel(kind)?;
        let text = delta.cast::<PyString>().ok()?;
        if text.len().ok()? == 0 {
            return None;
        }
        if !self.holding {
            return Some(channel);
        }
        self.progress.push((channel, text.clone().unbind()));
        None
    }

    fn verify_tools(
        &mut self,
        response: &Bound<'_, PyDict>,
        validate: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        if self.holding {
            self.frames = validate
                .call1((std::mem::take(&mut self.frames), response))?
                .extract()?;
            self.verified = true;
        }
        Ok(())
    }

    fn forward(
        &mut self,
        frame: Bound<'_, PyBytes>,
        settled: Option<bool>,
        limit: usize,
        error: &Bound<'_, PyType>,
    ) -> PyResult<Batch> {
        // Only the original terminal failure can escape a rejected proposal.
        if !self.holding || settled == Some(false) {
            self.frames.clear();
            self.progress.clear();
            return Ok((vec![frame.unbind()], Vec::new()));
        }
        let size = frame.as_bytes().len();
        if size > limit.saturating_sub(self.held_bytes) {
            return Err(PyErr::from_value(error.call1((
                "model_tool_stream_too_large",
                "Model tool stream exceeded its bounded buffer",
            ))?));
        }
        self.held_bytes += size;
        self.frames.push(frame.unbind());
        if settled.is_none() {
            return Ok((Vec::new(), Vec::new()));
        }
        if !self.verified {
            return Err(PyErr::from_value(error.call1((
                "model_tool_stream_conflict",
                "Streamed tool facts were not verified",
            ))?));
        }
        Ok((
            std::mem::take(&mut self.frames),
            std::mem::take(&mut self.progress),
        ))
    }

    /// Use the same digest as persisted receipts. Retain just one digest and
    /// the exact integer, including provider offsets beyond machine precision.
    fn accept(
        &mut self,
        event: &Bound<'_, PyDict>,
        digest: &Bound<'_, PyAny>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<bool> {
        let py = event.py();
        let key = intern!(py, "sequence_number");
        let supplied = event.get_item(key)?;
        if supplied.is_none() && self.last.is_none() {
            self.unnumbered = true;
            return Ok(true);
        }
        let number = if self.mimo {
            let next = match &self.last {
                None => 0_i32.into_pyobject(py)?.into_any(),
                Some((last, _)) => last.bind(py).add(1)?,
            };
            event.set_item(key, &next)?;
            next
        } else {
            supplied.unwrap_or_else(|| py.None().into_bound(py))
        };
        let current = digest.call1((event,))?;
        if !self.mimo {
            if self.unnumbered || !number.is_exact_instance_of::<PyInt>() || number.lt(0)? {
                return Err(PyErr::from_value(error.call1((
                    "model_event_sequence_invalid",
                    "Model event sequence is missing or invalid",
                ))?));
            }
            if let Some((last, previous)) = &self.last {
                if number.eq(last)? && current.eq(previous)? {
                    return Ok(false);
                }
                if !number.eq(last.bind(py).add(1)?)? {
                    return Err(PyErr::from_value(error.call1((
                        "model_event_sequence_conflict",
                        "Model event is conflicting, missing or out of order",
                    ))?));
                }
            }
        }
        self.last = Some((number.unbind(), current.unbind()));
        Ok(true)
    }
}

// Codex codex-client/src/retry.rs caps physical attempts. Local admission
// refusals never touch the network and share a separate cap across routes.
const ATTEMPTS: usize = 3;
type Obj<'py> = Bound<'py, PyAny>;

#[pyclass(module = "xcagi_core")]
struct GatewayAttempts {
    #[pyo3(get)]
    index: usize,
    identities: Py<PyList>,
    denials: usize,
}

#[pymethods]
impl GatewayAttempts {
    #[new]
    fn new(
        primary: &Obj<'_>,
        routes: &Bound<'_, PyTuple>,
        authorized: &Obj<'_>,
        active: &Obj<'_>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<Self> {
        let identities = PyList::empty(routes.py());
        if (1..=ATTEMPTS).contains(&routes.len()) && routes.get_item(0)?.eq(primary)? {
            for route in routes.iter() {
                identities.append(route.getattr(intern!(routes.py(), "identity"))?)?;
            }
        }
        if identities.is_empty() || !identities.eq(authorized)? {
            return Err(PyErr::from_value(error.call1((
                409,
                "Authorized model routes no longer match this task",
            ))?));
        }
        if !authorized.contains(active)? {
            return Err(PyErr::from_value(error.call1((
                409,
                "The task's effective model route is no longer authorized",
            ))?));
        }
        Ok(Self {
            index: authorized.call_method1("index", (active,))?.extract()?,
            identities: identities.unbind(),
            denials: 0,
        })
    }

    #[getter]
    fn identity<'py>(&self, py: Python<'py>) -> PyResult<Obj<'py>> {
        self.identities.bind(py).get_item(self.index)
    }

    #[classattr]
    const LIMIT: usize = ATTEMPTS;

    fn defer(
        &mut self,
        after: &str,
        delay: &Obj<'_>,
        remaining: &Obj<'_>,
        deadline: f64,
    ) -> PyResult<(f64, bool)> {
        self.denials += 1;
        let wait = delay.call1((self.denials, after))?.extract()?;
        Ok((
            wait,
            self.denials < ATTEMPTS && remaining.call1((deadline,))?.gt(wait)?,
        ))
    }

    // Verify original history both when planning and after the asynchronous
    // wait. Provider-bound material may only retry on its existing route.
    fn retryable(&self, attempt: usize, scope: &str, body: &Row<'_>) -> PyResult<bool> {
        let portable = self.can_switch(body)?;
        Ok(attempt < ATTEMPTS && (scope == "any" || (scope == "portable" && portable)))
    }

    fn advance(&mut self, body: &Row<'_>) -> PyResult<bool> {
        let switch = self.can_switch(body)?;
        self.index += usize::from(switch);
        Ok(switch)
    }
}

impl GatewayAttempts {
    fn can_switch(&self, body: &Row<'_>) -> PyResult<bool> {
        Ok(self.index + 1 < self.identities.bind(body.py()).len()
            && crate::request::portable_fallback_body(body)?)
    }
}

fn identity(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyString>()
        && (1..=256).contains(&value.len()?)
        && value
            .call_method0(intern!(value.py(), "isprintable"))?
            .is_truthy()?)
}

// Persist the observed provider before deciding whether to publish its output.
// Only a reconciled, host-validated receipt may supply the original identity.
#[pyfunction]
fn provider_identity(
    call: &Row<'_>,
    response: &Row<'_>,
    expected: &Obj<'_>,
    terminal: bool,
    digest: &Obj<'_>,
    reason: &Obj<'_>,
    error: &Bound<'_, PyType>,
) -> PyResult<bool> {
    let py = call.py();
    let reconciled = expected.is_none();
    let id = dict_field!(response, "id");
    if !reconciled {
        if terminal {
            call.set_item(
                intern!(py, "provider_response_digest"),
                digest.call1((response,))?,
            )?;
        }
        let prior = dict_field!(call, "provider_response_id");
        if prior.is_truthy()? && !id.eq(&prior)? {
            return Err(PyErr::from_value(error.call1((
                "model_response_identity_conflict",
                "Original response identity changed",
            ))?));
        }
    }
    let model = if reconciled {
        response.as_any().get_item("model")?
    } else {
        let value = dict_field!(response, "model");
        if identity(&value)? {
            value
        } else {
            response.py().None().into_bound(response.py())
        }
    };
    let matches = reconciled || model.eq(expected)?;
    call.set_item(intern!(py, "observed_model"), model)?;
    call.set_item(intern!(py, "model_identity_verified"), matches)?;
    if reconciled {
        call.set_item(intern!(py, "gateway_attempts_verified"), true)?;
        call.set_item(
            intern!(py, "termination_reason"),
            reason.call1((response,))?,
        )?;
        call.set_item(
            intern!(py, "provider_response_digest"),
            digest.call1((response,))?,
        )?;
    }
    if identity(&id)? {
        call.set_item(intern!(py, "provider_response_id"), id)?;
    }
    if terminal && !reconciled {
        call.set_item(
            intern!(py, "termination_reason"),
            reason.call1((response,))?,
        )?;
    }
    Ok(matches)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<GatewayAttempts>()?;
    m.add_function(wrap_pyfunction!(provider_identity, m)?)?;
    m.add_class::<EventSequence>()
}
