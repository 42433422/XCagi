//! Codex codex-api/src/sse/responses.rs and core/src/session/turn.rs separate
//! output events from the terminal snapshot. XCAGI also requires the original
//! provider identity, settlement and fresh authorization before tool release.
use crate::stream::delta_channel;
mod responses;
pub mod routing;
pub use responses::Responses;

// Provider Responses IDs are opaque and may include a gateway routing envelope.
// Do not widen the generic model, thread, turn, or item identity contract.
const MAX_PROVIDER_RESPONSE_ID_CHARS: usize = 1024;

fn valid_provider_response_id(id: &str) -> bool {
    !crate::recovery::blank(id)
        && id.chars().take(MAX_PROVIDER_RESPONSE_ID_CHARS + 1).count()
            <= MAX_PROVIDER_RESPONSE_ID_CHARS
        && id
            .chars()
            .all(|c| !c.is_control() && (!c.is_whitespace() || c == ' '))
}

/// A provider may retry internally even with Codex transport retries disabled.
/// Market qualification also checks the nested LiteLLM adapter, whereas the
/// durable marketplace receipt attests to the outer gateway only.
pub fn single_attempt<E>(
    kind: &str,
    probe_provider: Option<&str>,
    mut exact: impl FnMut(&str, &str) -> Result<bool, E>,
) -> Result<Option<bool>, E> {
    let market = kind == "market";
    if kind == "litellm" || probe_provider.is_some_and(|id| !market || id == "litellm") {
        if !exact("x-litellm-attempted-retries", "0")?
            || !exact("x-litellm-attempted-fallbacks", "0")?
        {
            return Ok(Some(false));
        }
    } else if !market {
        return Ok(None);
    }
    Ok(Some(
        !market
            || exact("x-xcmax-upstream-attempts", "1")?
                && exact("x-xcmax-upstream-fallbacks", "0")?,
    ))
}

pub fn observed_attempt<V: crate::context::View>(call: &V) -> Result<bool, V::Error> {
    let kind = call.field("gateway_kind")?;
    Ok(kind.equals("responses")?
        || (kind.equals("market")? || kind.equals("litellm")?)
            && call.field("gateway_attempts_verified")?.is_true())
}

#[test]
fn probe_requires_the_nested_adapter_but_direct_execution_has_no_proxy() {
    let check = |kind, id| {
        single_attempt(kind, id, |key, _| Ok::<_, ()>(key.starts_with("x-xcmax"))).unwrap()
    };
    assert_eq!(check("market", None), Some(true));
    assert_eq!(check("market", Some("litellm")), Some(false));
    assert_eq!(check("litellm", None), Some(false));
    assert_eq!(check("responses", None), None);
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StreamError {
    EventTooLarge,
    InvalidSequence,
    SequenceConflict,
    IdentityMissing,
    CustomTool,
    TerminalMismatch,
    BufferLimit,
    UnverifiedTools,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Ordering {
    Unnumbered,
    Original,
    Renumber(u128),
    Duplicate,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Stage {
    pub channel: Option<&'static str>,
    pub terminal: bool,
    pub item_done: bool,
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn response_terminal_status(kind: &str) -> Option<&'static str> {
    match kind {
        "response.completed" => Some("completed"),
        "response.failed" => Some("failed"),
        "response.incomplete" => Some("incomplete"),
        _ => None,
    }
}

type Rejection = (String, &'static str, bool);

/// Both the private gateway and its native consumer use the same terminal
/// failure code. Text-only failures still have a billable response to retain.
fn rejection<V: crate::context::View>(response: &V) -> Result<Option<Rejection>, V::Error> {
    let Some((reason, withheld)) = crate::request::completion(response)? else {
        return Ok(None);
    };
    let status = response.field("status")?;
    let code = status
        .string()
        .filter(|s| *s != "completed")
        .unwrap_or(reason);
    Ok(Some((format!("model_response_{code}"), reason, withheld)))
}

#[derive(PartialEq, Clone, Copy)]
enum End {
    Open,
    Pending(&'static str),
    Completed,
    Verified,
    Rejected,
    Closed,
}

/// Coalesce only visible deltas. Held tool frames reach this buffer after
/// settlement and reauthorization. Limits count Unicode characters, not bytes.
#[derive(Default)]
struct Display {
    reasoning: String,
    reply: String,
    last: f64,
}

impl Display {
    fn publish(
        &mut self,
        now: f64,
        piece: Option<(&str, &str)>,
    ) -> Option<std::collections::BTreeMap<&'static str, String>> {
        if let Some((channel, text)) = piece {
            let target = match channel {
                "reply" => &mut self.reply,
                "reasoning" => &mut self.reasoning,
                _ => return None,
            };
            // A single provider chunk can greatly exceed the preview capacity.
            if let Some((offset, _)) = text.char_indices().rev().nth(3999) {
                target.clear();
                target.push_str(&text[offset..]);
            } else {
                target.push_str(text);
                if let Some((offset, _)) = target.char_indices().rev().nth(3999) {
                    target.drain(..offset);
                }
            }
            if now - self.last < 0.8
                && self.reasoning.chars().count() + self.reply.chars().count() < 120
            {
                return None;
            }
        }
        if self.reasoning.is_empty() && self.reply.is_empty() {
            return None;
        }
        self.last = now;
        Some(
            [
                ("reasoning", std::mem::take(&mut self.reasoning)),
                ("reply", std::mem::take(&mut self.reply)),
            ]
            .into_iter()
            .filter(|(_, s)| !s.is_empty())
            .collect(),
        )
    }
}

pub type Batch<F, T> = (Vec<F>, Vec<(&'static str, T)>);

/// The host owns parsing, durable identity checks and I/O. Store the original
/// frames and text, so even a large tool stream needs no second encoding.
pub struct ModelStream<F = Vec<u8>, T = String> {
    phase: &'static str,
    frame: usize,
    identified: bool,
    holding: bool,
    end: End,
    held_bytes: usize,
    display: Display,
    frames: Vec<F>,
    progress: Vec<(&'static str, T)>,
    mimo: bool,
    unnumbered: bool,
    last: Option<(u128, String)>,
}

impl<F, T> ModelStream<F, T> {
    pub fn new(vendor: &str) -> Self {
        Self {
            phase: "first_event",
            frame: 0,
            identified: false,
            holding: false,
            end: End::Open,
            held_bytes: 0,
            display: Display::default(),
            frames: Vec::new(),
            progress: Vec::new(),
            mimo: vendor == "xiaomi",
            unnumbered: false,
            last: None,
        }
    }

    pub fn publish(
        &mut self,
        now: f64,
        piece: Option<(&str, &str)>,
    ) -> Option<std::collections::BTreeMap<&'static str, String>> {
        self.display.publish(now, piece)
    }

    pub fn phase(&self) -> &'static str {
        self.phase
    }

    pub fn frame(&self) -> usize {
        self.frame
    }

    pub fn reading(&mut self) {
        self.phase = if self.frame == 0 {
            "first_event"
        } else {
            "stream_idle"
        };
    }

    pub fn begin(&mut self, bytes: usize, limit: usize) -> Result<(), StreamError> {
        if self.end != End::Open {
            return Err(StreamError::TerminalMismatch);
        }
        self.frame += 1;
        self.phase = "event_shape";
        if bytes > limit {
            return Err(StreamError::EventTooLarge);
        }
        Ok(())
    }

    /// Only a byte-equivalent canonical receipt may repeat at the same offset.
    /// MiMo can start numbering late and omit or reset subsequent offsets.
    pub fn sequence(
        &mut self,
        number: Option<u128>,
        digest: impl Into<String>,
    ) -> Result<Ordering, StreamError> {
        let order = if number.is_none() && self.last.is_none() {
            self.unnumbered = true;
            Ordering::Unnumbered
        } else if self.mimo {
            let next = self.last.as_ref().map_or(0, |(n, _)| n + 1);
            self.last = Some((next, String::new()));
            Ordering::Renumber(next)
        } else {
            let n = number
                .filter(|_| !self.unnumbered)
                .ok_or(StreamError::InvalidSequence)?;
            let digest = digest.into();
            if let Some((last, previous)) = &self.last {
                if *last == n && *previous == digest {
                    return Ok(Ordering::Duplicate);
                }
                if last.checked_add(1) != Some(n) {
                    return Err(StreamError::SequenceConflict);
                }
            }
            self.last = Some((n, digest));
            Ordering::Original
        };
        self.phase = "event_identity";
        Ok(order)
    }

    /// Supply identity only after the host has authenticated and recorded it.
    pub fn identify(&mut self, authenticated: bool) -> Result<(), StreamError> {
        self.identified |= authenticated;
        if !self.identified {
            return Err(StreamError::IdentityMissing);
        }
        Ok(())
    }

    pub fn stage(
        &mut self,
        kind: &str,
        tool: bool,
        delta: Option<T>,
    ) -> Result<Stage, StreamError> {
        if self.end != End::Open {
            return Err(StreamError::TerminalMismatch);
        }
        if !self.identified {
            return Err(StreamError::IdentityMissing);
        }
        if kind.starts_with("response.custom_tool_call_input.") {
            return Err(StreamError::CustomTool);
        }
        self.holding |= tool || kind.starts_with("response.function_call_arguments.");
        let mut channel = None;
        if let (Some(name), Some(piece)) = (delta_channel(kind), delta) {
            if self.holding {
                self.progress.push((name, piece));
            } else {
                channel = Some(name);
            }
        }
        self.end = response_terminal_status(kind).map_or(End::Open, End::Pending);
        Ok(Stage {
            channel,
            terminal: self.end != End::Open,
            item_done: kind == "response.output_item.done",
        })
    }

    pub fn terminal(&mut self, kind: &str, status: &str) -> Result<(), StreamError> {
        self.phase = "terminal_output";
        let expected = std::mem::replace(&mut self.end, End::Closed);
        if !matches!(expected, End::Pending(s) if s == status && kind.strip_prefix("response.") == Some(s))
        {
            return Err(StreamError::TerminalMismatch);
        }
        self.end = if status == "completed" {
            End::Completed
        } else {
            End::Rejected
        };
        Ok(())
    }

    pub fn verify_tools<E>(
        &mut self,
        validate: impl FnOnce(Vec<F>) -> Result<Vec<F>, E>,
    ) -> Result<(), E> {
        if self.holding && self.end == End::Completed {
            self.end = End::Closed;
            self.frames = validate(std::mem::take(&mut self.frames))?;
            self.end = End::Verified;
        }
        Ok(())
    }

    /// Pass a settlement only after the usage ledger and session have been
    /// checked. A terminal rejection discards the entire held proposal.
    pub fn forward(
        &mut self,
        frame: F,
        size: usize,
        settled: Option<bool>,
        limit: usize,
    ) -> Result<Batch<F, T>, StreamError> {
        if !self.identified {
            return Err(StreamError::IdentityMissing);
        }
        let end = self.end;
        match (end, settled) {
            (End::Open, None) => {}
            (End::Completed | End::Verified, Some(_)) | (End::Rejected, Some(false)) => {
                self.end = End::Closed
            }
            _ => return Err(StreamError::TerminalMismatch),
        }
        if !self.holding || settled == Some(false) {
            self.frames.clear();
            self.progress.clear();
            return Ok((vec![frame], Vec::new()));
        }
        if size > limit.saturating_sub(self.held_bytes) {
            return Err(StreamError::BufferLimit);
        }
        self.held_bytes += size;
        self.frames.push(frame);
        if settled.is_none() {
            return Ok((Vec::new(), Vec::new()));
        }
        if end != End::Verified {
            return Err(StreamError::UnverifiedTools);
        }
        Ok((
            std::mem::take(&mut self.frames),
            std::mem::take(&mut self.progress),
        ))
    }
}

/// Codex codex-client/src/retry.rs caps physical requests. Local admission
/// refusals never touch the network and share a separate cap across routes.
pub struct GatewayAttempts {
    identities: Vec<String>,
    index: usize,
    attempt: usize,
    denials: usize,
}

impl GatewayAttempts {
    pub const LIMIT: usize = 3;

    pub fn new(
        identities: Vec<String>,
        authorized: &[String],
        active: Option<&str>,
    ) -> Result<Self, &'static str> {
        if !(1..=Self::LIMIT).contains(&identities.len()) || identities != authorized {
            return Err("Authorized model routes no longer match this task");
        }
        let index = identities
            .iter()
            .position(|id| Some(id.as_str()) == active)
            .ok_or("The task's effective model route is no longer authorized")?;
        Ok(Self {
            identities,
            index,
            attempt: 0,
            denials: 0,
        })
    }

    pub fn index(&self) -> usize {
        self.index
    }
    pub fn identity(&self) -> &str {
        &self.identities[self.index]
    }

    pub fn begin(&mut self) -> Option<usize> {
        if self.attempt == Self::LIMIT {
            return None;
        }
        self.attempt += 1;
        Some(self.attempt)
    }

    pub fn defer<E>(
        &mut self,
        delay: impl FnOnce(usize) -> Result<f64, E>,
        remaining: impl FnOnce() -> Result<f64, E>,
    ) -> Result<(f64, bool), E> {
        self.denials += 1;
        Self::backoff(self.denials, delay, remaining)
    }

    // Local refusals and physical attempts have independent counters but one
    // absolute deadline. Never shorten a provider's Retry-After to fit it.
    fn backoff<E>(
        count: usize,
        delay: impl FnOnce(usize) -> Result<f64, E>,
        remaining: impl FnOnce() -> Result<f64, E>,
    ) -> Result<(f64, bool), E> {
        let wait = delay(count)?;
        Ok((wait, count < Self::LIMIT && remaining()? > wait))
    }

    pub fn retryable(&self, scope: &str, portable: bool) -> bool {
        self.attempt < Self::LIMIT
            && (scope == "any" || (scope == "portable" && self.can_switch(portable)))
    }

    fn can_switch(&self, portable: bool) -> bool {
        self.index + 1 < self.identities.len() && portable
    }

    /// Re-evaluate the original history after backoff. Provider-bound material
    /// may only retry on its original route.
    pub fn advance(&mut self, portable: bool) -> bool {
        let switch = self.can_switch(portable);
        self.index += usize::from(switch);
        switch
    }
}
#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::verification::Row;
    use pyo3::exceptions::PyValueError;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBytes, PyDict, PyInt, PyList, PyString, PyTuple, PyType},
    };

    type Obj<'py> = Bound<'py, PyAny>;

    fn optional_response(kind: &str) -> bool {
        let Some((event, action)) = kind.rsplit_once('.') else {
            return false;
        };
        match event {
            "response.output_item"
            | "response.content_part"
            | "response.reasoning_summary_part" => matches!(action, "added" | "done"),
            "response.function_call_arguments"
            | "response.output_text"
            | "response.reasoning_summary_text" => matches!(action, "delta" | "done"),
            _ => false,
        }
    }

    impl StreamError {
        fn exception(self, error: &Bound<'_, PyType>) -> PyErr {
            let args = match self {
                Self::EventTooLarge => (
                    "model_event_too_large",
                    "Model event exceeded its byte budget",
                ),
                Self::IdentityMissing => (
                    "model_identity_missing",
                    "Gateway streamed output before its model identity",
                ),
                Self::InvalidSequence => (
                    "model_event_sequence_invalid",
                    "Model event sequence is missing or invalid",
                ),
                Self::SequenceConflict => (
                    "model_event_sequence_conflict",
                    "Model event is conflicting, missing or out of order",
                ),
                Self::TerminalMismatch => (
                    "model_terminal_state_invalid",
                    "Gateway terminal event does not match its response state",
                ),
                Self::BufferLimit => (
                    "model_tool_stream_too_large",
                    "Model tool stream exceeded its bounded buffer",
                ),
                Self::UnverifiedTools => (
                    "model_tool_stream_conflict",
                    "Streamed tool facts were not verified",
                ),
                Self::CustomTool => ("item_type_not_allowed", "custom_tool_call"),
            };
            error
                .call1(args)
                .map(PyErr::from_value)
                .unwrap_or_else(|err| err)
        }
    }

    #[pyclass(module = "xcagi_core")]
    struct EventSequence {
        inner: ModelStream<Py<PyBytes>, Py<PyString>>,
        // An upstream counter can start above u128. Only its distance from the
        // first event is needed. Keep that origin exact without re-encoding it.
        origin: Option<Py<PyAny>>,
    }

    fn text(delta: &Obj<'_>) -> Option<Py<PyString>> {
        let piece = delta.cast::<PyString>().ok()?;
        (piece.len().ok()? != 0).then(|| piece.clone().unbind())
    }

    #[pymethods]
    impl EventSequence {
        #[new]
        fn new(vendor: &str) -> Self {
            Self {
                inner: ModelStream::new(vendor),
                origin: None,
            }
        }

        #[getter]
        fn phase(&self) -> &'static str {
            self.inner.phase()
        }

        #[getter]
        fn frame(&self) -> usize {
            self.inner.frame()
        }

        #[pyo3(signature=(now, piece=None))]
        fn publish(
            &mut self,
            now: f64,
            piece: Option<(&str, &str)>,
        ) -> Option<std::collections::BTreeMap<&'static str, String>> {
            self.inner.publish(now, piece)
        }

        fn reading(&mut self) {
            self.inner.reading();
        }

        /// Neither a comment with a retained SSE ID nor a duplicate renews the idle deadline.
        fn receive<'py>(
            &mut self,
            event: &Obj<'py>,
            limit: usize,
            decode: &Obj<'py>,
            digest: &Obj<'py>,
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
            self.inner
                .begin(data.extract::<&str>()?.len(), limit)
                .map_err(|e| e.exception(error))?;
            let payload = decode
                .call1((data,))?
                .cast_into::<PyDict>()
                .map_err(|_| PyValueError::new_err("Invalid model event"))?;
            let key = intern!(py, "sequence_number");
            let supplied = payload.get_item(key)?;
            let receipt = if !self.inner.mimo && (supplied.is_some() || self.inner.last.is_some()) {
                digest.call1((&payload,))?.extract::<String>()?
            } else {
                String::new()
            };
            let number = match supplied {
                None => None,
                Some(_) if self.inner.mimo => Some(0),
                Some(n) => {
                    if !n.is_exact_instance_of::<PyInt>() || n.lt(0)? {
                        return Err(StreamError::InvalidSequence.exception(error));
                    }
                    let origin = self.origin.get_or_insert_with(|| n.clone().unbind());
                    let offset = n
                        .sub(origin.bind(py))?
                        .extract::<u128>()
                        .map_err(|_| StreamError::SequenceConflict.exception(error))?;
                    Some(offset)
                }
            };
            match self
                .inner
                .sequence(number, receipt)
                .map_err(|e| e.exception(error))?
            {
                Ordering::Duplicate => return Ok(None),
                Ordering::Renumber(next) => {
                    payload.set_item(key, next)?;
                    // The canonical encoder also rejects malformed Unicode.
                    digest
                        .call1((&payload,))
                        .inspect_err(|_| self.inner.phase = "event_shape")?;
                }
                _ => {}
            }
            // Only optional item/delta envelopes can omit identity. Hash the
            // original event first, so null and absent are distinct replays.
            let response = intern!(py, "response");
            if payload.get_item(response)?.is_some_and(|v| v.is_none()) {
                let kind = payload
                    .get_item(intern!(py, "type"))?
                    .unwrap_or(event.getattr("event")?);
                if kind.extract::<&str>().is_ok_and(optional_response) {
                    payload.del_item(response)?;
                }
            }
            Ok(Some(payload))
        }

        /// The host calls this only after its awaited SQL identity check succeeds.
        fn stage_event(
            &mut self,
            payload: &Row<'_>,
            kind: &Obj<'_>,
            validate: &Obj<'_>,
            reject_custom: &Obj<'_>,
            error: &Bound<'_, PyType>,
        ) -> PyResult<(Option<&'static str>, bool, bool)> {
            self.inner
                .identify(payload.contains(intern!(payload.py(), "response"))?)
                .map_err(|e| e.exception(error))?;
            kind.hash()?;
            let name = kind.str()?;
            let kind = name.to_str()?;
            let tool = if matches!(
                kind,
                "response.output_item.done" | "response.output_item.added"
            ) {
                self.inner.phase = "delta_item";
                let item = dict_field!(payload, "item");
                validate.call1((&item,))?;
                dict_field!(item.cast::<PyDict>()?, "type").eq("function_call")?
            } else {
                false
            };
            let stage = match self
                .inner
                .stage(kind, tool, text(&dict_field!(payload, "delta")))
            {
                Err(StreamError::CustomTool) => {
                    return Err(PyErr::from_value(reject_custom.call0()?))
                }
                result => result.map_err(|e| e.exception(error))?,
            };
            Ok((stage.channel, stage.terminal, stage.item_done))
        }

        fn finish(
            &mut self,
            kind: &str,
            response: &Row<'_>,
            validate: &Obj<'_>,
            tools: &Obj<'_>,
            error: &Bound<'_, PyType>,
        ) -> PyResult<()> {
            self.inner.phase = "terminal_output";
            validate.call1((response,))?;
            let status = dict_field!(response, "status");
            self.inner
                .terminal(kind, status.str()?.to_str()?)
                .map_err(|e| e.exception(error))?;
            if status.eq("completed")? {
                self.verify_tools(response, tools)?;
            }
            self.inner.phase = "settlement";
            Ok(())
        }

        // Compatibility API for a caller that already validated the event.
        fn stage(
            &mut self,
            kind: &str,
            tool: bool,
            delta: &Obj<'_>,
        ) -> PyResult<Option<&'static str>> {
            self.inner.identified = true;
            self.inner
                .stage(kind, tool, text(delta))
                .map(|s| s.channel)
                .map_err(|e| PyValueError::new_err(format!("{e:?}")))
        }

        fn verify_tools(&mut self, response: &Row<'_>, validate: &Obj<'_>) -> PyResult<()> {
            // The low-level stage/verify API receives an already-validated
            // final snapshot, without a decoded SSE envelope.
            if self.inner.frame == 0 && self.inner.end == End::Open {
                self.inner.end = End::Completed;
            }
            self.inner
                .verify_tools(|frames| validate.call1((frames, response))?.extract())
        }

        fn forward(
            &mut self,
            frame: Bound<'_, PyBytes>,
            settled: Option<bool>,
            limit: usize,
            error: &Bound<'_, PyType>,
        ) -> PyResult<Batch<Py<PyBytes>, Py<PyString>>> {
            let size = frame.as_bytes().len();
            self.inner
                .forward(frame.unbind(), size, settled, limit)
                .map_err(|e| e.exception(error))
        }
    }

    #[pyclass(name = "GatewayAttempts", module = "xcagi_core")]
    struct PyGatewayAttempts(GatewayAttempts);

    #[pymethods]
    impl PyGatewayAttempts {
        #[new]
        fn new(
            primary: &Obj<'_>,
            routes: &Bound<'_, PyTuple>,
            authorized: &Obj<'_>,
            active: &Obj<'_>,
            error: &Bound<'_, PyType>,
        ) -> PyResult<Self> {
            let mut ids = Vec::new();
            if (1..=GatewayAttempts::LIMIT).contains(&routes.len())
                && routes.get_item(0)?.eq(primary)?
            {
                for route in routes.iter() {
                    ids.push(route.getattr(intern!(routes.py(), "identity"))?.extract()?);
                }
            }
            let authorized = authorized
                .cast::<PyList>()
                .ok()
                .and_then(|v| v.extract::<Vec<String>>().ok())
                .unwrap_or_default();
            match GatewayAttempts::new(ids, &authorized, active.extract::<&str>().ok()) {
                Ok(state) => Ok(Self(state)),
                Err(message) => Err(PyErr::from_value(error.call1((409, message))?)),
            }
        }

        #[getter]
        fn identity(&self) -> &str {
            self.0.identity()
        }

        #[getter]
        fn index(&self) -> usize {
            self.0.index()
        }

        #[classattr]
        const LIMIT: usize = GatewayAttempts::LIMIT;

        fn begin(&mut self) -> Option<usize> {
            self.0.begin()
        }

        fn defer(
            &mut self,
            after: &str,
            delay: &Obj<'_>,
            remaining: &Obj<'_>,
            deadline: f64,
        ) -> PyResult<(f64, bool)> {
            self.0.defer(
                |n| delay.call1((n, after))?.extract(),
                || remaining.call1((deadline,))?.extract(),
            )
        }

        fn retryable(&self, scope: &str, body: &Row<'_>) -> PyResult<bool> {
            Ok(self
                .0
                .retryable(scope, scope == "portable" && self.portable(body)?))
        }

        fn backoff(
            &self,
            after: &Obj<'_>,
            delay: &Obj<'_>,
            remaining: &Obj<'_>,
            deadline: f64,
        ) -> PyResult<Option<f64>> {
            let (wait, allowed) = GatewayAttempts::backoff(
                self.0.attempt,
                |n| delay.call1((n, after))?.extract(),
                || remaining.call1((deadline,))?.extract(),
            )?;
            Ok(allowed.then_some(wait))
        }

        fn advance(&mut self, body: &Row<'_>) -> PyResult<bool> {
            Ok(self.0.advance(self.portable(body)?))
        }
    }

    impl PyGatewayAttempts {
        fn portable(&self, body: &Row<'_>) -> PyResult<bool> {
            Ok(self.0.can_switch(true) && crate::request::portable_fallback_body(body)?)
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
        let valid_id = id.is_instance_of::<PyString>()
            && valid_provider_response_id(&id.extract::<String>()?)
            && id.call_method0(intern!(py, "isprintable"))?.is_truthy()?;
        if !id.is_none() && !valid_id {
            return Err(PyErr::from_value(error.call1((
                "model_identity_missing",
                "Gateway response ID is invalid",
            ))?));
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
        if valid_id {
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

    #[pyfunction(signature=(kind,headers,probe_provider=None))]
    fn single_gateway_attempt(
        kind: &str,
        headers: &Obj<'_>,
        probe_provider: Option<&str>,
    ) -> PyResult<Option<bool>> {
        super::single_attempt(kind, probe_provider, |key, expected| {
            let items = headers.call_method1(intern!(headers.py(), "get_list"), (key,))?;
            Ok(items.len()? == 1 && items.get_item(0)?.eq(expected)?)
        })
    }

    /// In the run CAS, settled usage outranks both 429 and provider refusal.
    /// Like Codex RetryOn, classify the transport separately from retry admission.
    #[pyfunction]
    fn provider_failure(
        call: Option<&Row<'_>>,
        details: &Row<'_>,
        rate_limited: bool,
        refusal_kind: Option<&str>,
    ) -> PyResult<()> {
        if (rate_limited || refusal_kind.is_some())
            && !dict_field!(details, "outcome").eq("settled")?
        {
            details.set_item("outcome", "not_started")?;
            details.set_item("retryable", refusal_kind.is_none())?;
            if let Some(kind) = refusal_kind {
                details.set_item("failure_kind", kind)?;
            }
        }
        if let Some(call) = call {
            if crate::request::gateway_terminal(call)? && !dict_field!(call, "usage").is_none() {
                details.set_item("outcome", "settled")?;
                details.set_item("retryable", false)?;
            }
            let reason = dict_field!(call, "termination_reason");
            if reason.is_truthy()? {
                details.set_item("termination_reason", reason)?;
            }
        }
        // The host emits a single flat failure. Provider text is never an
        // execution envelope and cannot supply a successful recovery receipt.
        let row = details.as_any();
        let (_, action, _) = crate::failure::recover(
            row,
            [row.clone()],
            || Ok([Ok(row.clone())]),
            |v, keys, default| crate::outcomes::message(v.cast()?, keys, default),
            || Ok(false),
        )?;
        details.set_item("recovery_action", action)?;
        if let Some(call) = call {
            call.set_item("diagnostic", details)?;
            call.set_item("duration_ms", details.as_any().get_item("elapsed_ms")?)?;
        }
        Ok(())
    }

    /// Bind a late terminal snapshot inside the same transaction as the usage
    /// receipt. Replaying the same snapshot may fill missing identity evidence.
    #[pyfunction]
    fn reconcile_provider_receipt<'py>(
        call: &Row<'py>,
        response: Option<&Row<'py>>,
        rejection: Option<&Row<'py>>,
        refusals: (Row<'py>, Obj<'py>),
        digest: &Obj<'py>,
        reason: &Obj<'py>,
        error: &Bound<'py, PyType>,
    ) -> PyResult<bool> {
        let (field, original) = match (response, rejection) {
            (Some(row), _) => ("reconciled_response", row),
            (None, Some(row)) => ("reconciled_rejection", row),
            _ => return Ok(false),
        };
        if let Some(prior) = call.get_item(field)? {
            if !digest.call1((prior,))?.eq(digest.call1((original,))?)? {
                return Err(PyErr::from_value(error.call1((
                    "model_receipt_conflict",
                    "Original terminal receipt cannot change",
                ))?));
            }
        } else {
            call.set_item(field, original)?;
        }
        let state = rejection
            .map(|row| row.get_item("state"))
            .transpose()?
            .flatten();
        call.set_item(
            "gateway_receipt_state",
            state.unwrap_or_else(|| intern!(call.py(), "completed").clone().into_any()),
        )?;
        if let Some(row) = response {
            provider_identity(
                call,
                row,
                &call.py().None().into_bound(call.py()),
                true,
                digest,
                reason,
                error,
            )?;
        }
        if let Some(row) = rejection {
            let code = dict_field!(row, "code");
            let message = refusals.0.get_item(code)?.unwrap_or(refusals.1);
            let diagnostic = PyDict::new(call.py());
            let prior = dict_field!(call, "diagnostic");
            if prior.is_truthy()? {
                diagnostic.update(prior.cast()?)?;
            }
            diagnostic.set_item("failure_kind", message.get_item(0)?)?;
            diagnostic.set_item("failure_reason", message.get_item(1)?)?;
            diagnostic.set_item("outcome", "not_started")?;
            diagnostic.set_item("retryable", false)?;
            call.set_item("diagnostic", diagnostic)?;
        }
        Ok(true)
    }

    #[pyfunction]
    fn has_legacy_runtime_binding(run: &Obj<'_>) -> PyResult<bool> {
        let py = run.py();
        let intent = run.getattr(intern!(py, "intent"))?;
        if intent.eq(intern!(py, "codex.runtime"))? {
            return Ok(true);
        }
        let meta = run.getattr(intern!(py, "metadata"))?;
        let row = meta.cast::<PyDict>()?;
        Ok(dict_field!(row, "runtime_type").eq(intern!(py, "codex"))?
            || row.contains(intern!(py, "codex_runtime"))?
            || row.contains(intern!(py, "_codex_queued_request"))?
            || row.contains(intern!(py, "_codex_system_prompt"))?
            || row.contains(intern!(py, "_codex_input_data"))?
            || row.contains(intern!(py, "_codex_history"))?
            || run
                .getattr(intern!(py, "final_output"))?
                .contains(intern!(py, "codex_result"))?)
    }

    #[pyfunction]
    fn runtime_binding_supported(metadata: &Row<'_>) -> PyResult<bool> {
        use pyo3::types::PyBool;
        let py = metadata.py();
        if let Some(version) = metadata.get_item(intern!(metadata.py(), "version"))? {
            return Ok(version.is_exact_instance_of::<PyInt>() && version.eq(1)?);
        }
        let generation = dict_field!(metadata, "generation");
        Ok(metadata.is_empty()
            || (generation.is_exact_instance_of::<PyInt>()
                && generation.eq(0)?
                && dict_field!(metadata, "runtime_status").eq("not_started")?
                && dict_field!(metadata, "coordinator_active").is(PyBool::new(py, false))
                && dict_field!(metadata, "revoked").is(PyBool::new(py, true))
                && !dict_field!(metadata, "calls").is_truthy()?
                && !dict_field!(metadata, "token_hashes").is_truthy()?
                && !dict_field!(metadata, "thread_id").is_truthy()?
                && !dict_field!(metadata, "model_requests").is_truthy()?
                && !dict_field!(metadata, "active_started_at").is_truthy()?
                && !dict_field!(metadata, "active_seconds").is_truthy()?
                && !dict_field!(metadata, "model_reconciliation_required").is_truthy()?))
    }

    // Codex thread_processor::collect_resume_override_mismatches compares the
    // original snapshot. XCAGI also freezes fallback order and the effective route.
    #[pyfunction]
    fn model_routes_match(metadata: &Row<'_>, identities: &Bound<'_, PyList>) -> PyResult<bool> {
        let primary = identities.get_item(0)?;
        let runtime = dict_field!(metadata, "xiaox_runtime");
        let py = metadata.py();
        let config = if let Ok(row) = runtime.cast_exact::<PyDict>() {
            dict_field!(row, "runtime_config")
        } else if runtime.is_truthy()? {
            runtime.call_method1(intern!(py, "get"), (intern!(py, "runtime_config"),))?
        } else {
            py.None().into_bound(py)
        };
        let matches = |row: &Row<'_>, key: &Bound<'_, PyString>| match row.get_item(key)? {
            Some(value) => value.eq(identities),
            None => Ok(identities.len() == 1),
        };
        let effective = metadata.get_item(intern!(py, "runtime_effective_model_route"))?;
        if dict_field!(metadata, "runtime_route_identity").ne(&primary)?
            || !matches(metadata, intern!(py, "runtime_authorized_model_routes"))?
            || !identities.contains(effective.as_ref().unwrap_or(&primary))?
        {
            return Ok(false);
        }
        match config.cast::<PyDict>() {
            Ok(row) => Ok(dict_field!(row, "route_identity").eq(primary)?
                && matches(row, intern!(py, "authorized_model_routes"))?),
            Err(_) => Ok(config.is_none()),
        }
    }

    #[pyfunction]
    fn provider_rejection(response: &Obj<'_>) -> PyResult<Option<Rejection>> {
        rejection(response)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        super::routing::python::register(m)?;
        native_functions!(m; single_gateway_attempt, provider_rejection, provider_failure)?;
        m.add_class::<PyGatewayAttempts>()?;
        native_functions!(m; provider_identity, response_terminal_status, reconcile_provider_receipt)?;
        m.add_class::<EventSequence>()?;
        native_functions!(m; has_legacy_runtime_binding, runtime_binding_supported, model_routes_match)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use StreamError::*;

    #[test]
    fn strict_offsets_deduplicate_only_identical_receipts() {
        let mut stream: ModelStream = ModelStream::new("openai");
        let start = 1 << 88;
        assert_eq!(
            stream.sequence(Some(start), "event"),
            Ok(Ordering::Original)
        );
        assert_eq!(
            stream.sequence(Some(start), "event"),
            Ok(Ordering::Duplicate)
        );
        assert_eq!(stream.sequence(Some(start), "other"), Err(SequenceConflict));
        assert_eq!(
            stream.sequence(Some(start + 2), "next"),
            Err(SequenceConflict)
        );
        assert_eq!(stream.sequence(None, ""), Err(InvalidSequence));
        let mut mimo: ModelStream = ModelStream::new("xiaomi");
        assert_eq!(mimo.sequence(None, ""), Ok(Ordering::Unnumbered));
        for (i, n) in [Some(123), None, Some(0)].into_iter().enumerate() {
            assert_eq!(mimo.sequence(n, ""), Ok(Ordering::Renumber(i as u128)));
        }
    }

    #[test]
    fn only_verified_settled_tool_frames_can_leave_once() {
        for (accepted, verified) in [(false, false), (true, false), (true, true)] {
            let mut stream = ModelStream::new("openai");
            assert_eq!(
                stream.stage("response.output_text.delta", false, Some("x")),
                Err(IdentityMissing)
            );
            stream.identify(true).unwrap();
            stream
                .stage("response.output_item.added", true, None)
                .unwrap();
            assert_eq!(
                stream.forward("tool", 4, None, 12).unwrap(),
                Batch::default()
            );
            let text = stream
                .stage("response.output_text.delta", false, Some("x"))
                .unwrap();
            assert_eq!(text.channel, None);
            assert_eq!(
                stream.forward("text", 4, None, 12).unwrap(),
                Batch::default()
            );
            let kind = if accepted {
                "response.completed"
            } else {
                "response.failed"
            };
            assert!(stream.stage(kind, false, None).unwrap().terminal);
            let status = kind.strip_prefix("response.").unwrap();
            stream.terminal(kind, status).unwrap();
            if verified {
                stream.verify_tools(Ok::<_, ()>).unwrap();
            }
            let release = stream.forward("end", 3, Some(accepted), 12);
            if !accepted {
                assert_eq!(release, Ok((vec!["end"], vec![])));
            } else if verified {
                assert_eq!(
                    release,
                    Ok((vec!["tool", "text", "end"], vec![("reply", "x")]))
                );
            } else {
                assert_eq!(release, Err(UnverifiedTools));
            }
            assert_eq!(
                stream.forward("end", 3, Some(accepted), 12),
                Err(TerminalMismatch)
            );
        }
    }

    #[test]
    fn retries_share_a_route_budget_but_refusals_do_not_spend_attempts() {
        let routes = vec!["first".into(), "next".into()];
        assert!(GatewayAttempts::new(routes.clone(), &routes, Some("other")).is_err());
        let mut state = GatewayAttempts::new(routes.clone(), &routes, Some("first")).unwrap();
        assert_eq!(state.begin(), Some(1));
        for expected in [true, true, false] {
            let (_, allowed) = state.defer::<()>(|_| Ok(1.0), || Ok(2.0)).unwrap();
            assert_eq!(allowed, expected);
        }
        for (left, allowed) in [(0.5, false), (1.0, false), (1.1, true)] {
            assert_eq!(
                GatewayAttempts::backoff::<()>(state.attempt, |n| Ok(n as f64), || Ok(left)),
                Ok((1.0, allowed))
            );
        }
        assert!(!state.retryable("portable", false));
        assert!(state.retryable("portable", true));
        assert!(!state.advance(false));
        assert_eq!(state.identity(), "first");
        assert_eq!(state.begin(), Some(2));
        assert!(state.advance(true));
        assert!(!state.retryable("portable", true));
        assert!(state.retryable("any", false));
        assert_eq!(state.begin(), Some(3));
        assert!(!state.retryable("any", true));
        assert_eq!(state.begin(), None);
    }
}

#[test]
fn display_flushes_by_count_time_or_terminal_without_splitting_unicode() {
    let mut stream = ModelStream::<Vec<u8>, String>::new("");
    assert!(stream.publish(0.1, Some(("reply", "片"))).is_none());
    let result = stream
        .publish(0.2, Some(("reasoning", &"文".repeat(119))))
        .unwrap();
    assert_eq!(result["reply"], "片");
    assert_eq!(result["reasoning"].chars().count(), 119);
    assert_eq!(
        stream.publish(2., Some(("reply", "一"))).unwrap()["reply"],
        "一"
    );
    assert!(stream.publish(2.1, Some(("reply", "二三"))).is_none());
    let tail = stream
        .publish(2.2, Some(("reply", &"🎯".repeat(3999))))
        .unwrap();
    assert_eq!(tail["reply"], format!("三{}", "🎯".repeat(3999)));
    assert!(stream.publish(2.3, Some(("reply", "结束"))).is_none());
    assert_eq!(stream.publish(2.3, None).unwrap()["reply"], "结束");
    assert!(stream.publish(2.3, None).is_none());
}
