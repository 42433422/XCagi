//! Codex codex-api/src/sse/responses.rs processes typed Responses events.
//! XCAGI must admit the provider identity before any output and release tools
//! only after checking their final snapshot, billing and renewed authorization.
use crate::stream::delta_channel;
use crate::verification::Row;
use pyo3::exceptions::PyValueError;
use pyo3::{
    intern,
    prelude::*,
    types::{PyBytes, PyDict, PyInt, PyString, PyType},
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

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<EventSequence>()
}
