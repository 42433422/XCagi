// Adapted from codex-api/src/sse/responses.rs. Only display text and
// reasoning summaries belong in the durable desktop/mobile progress feed.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn delta_channel(kind: &str) -> Option<&'static str> {
    match kind {
        "response.output_text.delta" => Some("reply"),
        "response.reasoning_summary_text.delta" => Some("reasoning"),
        _ => None,
    }
}

#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyBytes, PyDict, PyInt, PyString, PyType},
};

#[cfg(feature = "python")]
type Progress = (&'static str, Py<PyString>);
#[cfg(feature = "python")]
type Batch = (Vec<Py<PyBytes>>, Vec<Progress>);

/// The first frame selects strict ordering or an unnumbered stream. MiMo can
/// start numbering late and omit or reset numbers on tool and terminal frames.
#[cfg(feature = "python")]
#[derive(Default)]
#[pyclass(module = "xcagi_core")]
struct EventSequence {
    holding: bool,
    verified: bool,
    held_bytes: usize,
    frames: Vec<Py<PyBytes>>,
    progress: Vec<Progress>,
    mimo: bool,
    unnumbered: bool,
    last: Option<(Py<PyAny>, Py<PyAny>)>,
}

#[cfg(feature = "python")]
#[pymethods]
impl EventSequence {
    #[new]
    fn new(vendor: &str) -> Self {
        Self {
            mimo: vendor == "xiaomi",
            ..Self::default()
        }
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

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(delta_channel, m)?)?;
    m.add_class::<EventSequence>()
}
