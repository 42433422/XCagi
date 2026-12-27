//! Codex v2/{turn,item}.rs and core/src/stream_events_utils.rs. A notification
//! may open a message but only a committed lifecycle receipt can close it.
use crate::verification::{flag, text, Row};
use crate::TurnMessages;
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyInt, PyType},
};

type Obj<'py> = Bound<'py, PyAny>;

fn object(value: Obj<'_>) -> PyResult<Row<'_>> {
    if !value.is_truthy()? {
        return Ok(PyDict::new(value.py()));
    }
    Ok(value.cast_into::<PyDict>()?)
}

/// Preserve Python get() on legacy mappings, including errors on damaged
/// rows. Plain persisted dictionaries use borrowed keys and direct lookup.
pub(crate) fn read_field<'py>(row: &Obj<'py>, key: &Obj<'py>) -> PyResult<Obj<'py>> {
    match row.cast::<PyDict>() {
        Ok(values) => Ok(values
            .get_item(key)?
            .unwrap_or_else(|| row.py().None().into_bound(row.py()))),
        Err(_) => row.call_method1("get", (key,)),
    }
}

macro_rules! field {
    ($row:expr, $name:literal) => {{
        let row = $row;
        read_field(row, intern!(row.py(), $name).as_any())
    }};
}

/// A host exit never proves a completed native turn. Bind both counters
/// before inspecting the terminal status or any interrupted items.
fn current_turn<'py>(metadata: &Row<'py>) -> PyResult<Option<Obj<'py>>> {
    let prior = dict_field!(metadata, "runtime_attempt");
    if !prior.is_truthy()? {
        return Ok(None);
    }
    let ledger = dict_field!(metadata, "lifecycle");
    let turns = if ledger.is_truthy()? {
        field!(&ledger, "turns")?
    } else {
        ledger
    };
    let key = field!(&prior, "turn_id")?;
    if !turns.is_truthy()? {
        return Ok(None);
    }
    let turn = read_field(&turns, &key)?;
    Ok((turn.is_truthy()?
        && field!(&turn, "generation")?.eq(field!(&prior, "generation")?)?
        && field!(&turn, "host_attempt")?.eq(field!(&prior, "host_attempt")?)?)
    .then_some(turn))
}

fn ended(row: &Obj<'_>, statuses: &[&str]) -> PyResult<bool> {
    let status = field!(row, "native_status")?;
    status.hash()?;
    Ok(status
        .extract::<&str>()
        .is_ok_and(|s| statuses.contains(&s)))
}

fn missing_items(turn: &Obj<'_>) -> PyResult<bool> {
    if field!(turn, "native_status")?.eq("completed")? {
        let items = field!(turn, "items")?;
        if let Ok(rows) = items.cast::<PyDict>() {
            for (_, item) in rows.iter() {
                if !ended(&item, &crate::ITEM_ENDS)? {
                    return Ok(true);
                }
            }
        } else if items.is_truthy()? {
            for item in items.call_method0("values")?.try_iter()? {
                if !ended(&item?, &crate::ITEM_ENDS)? {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

#[pyfunction]
pub(crate) fn native_terminal_observed(metadata: &Row<'_>) -> PyResult<bool> {
    current_turn(metadata)?.map_or(Ok(false), |t| ended(&t, &crate::TURN_ENDS))
}

#[pyfunction]
fn native_item_completion_missing(metadata: &Row<'_>) -> PyResult<bool> {
    current_turn(metadata)?.map_or(Ok(false), |t| missing_items(&t))
}

#[pyfunction]
fn native_attempt_unsettled(metadata: &Row<'_>) -> PyResult<bool> {
    match current_turn(metadata)? {
        Some(t) => Ok(!ended(&t, &crate::TURN_ENDS)? || missing_items(&t)?),
        None => dict_field!(metadata, "runtime_attempt").is_truthy(),
    }
}

/// Runs inside the original generation-checked CAS, before a new attempt.
#[pyfunction]
fn reserve_turn_retry(metadata: &Row<'_>, evidence: bool) -> PyResult<bool> {
    let py = metadata.py();
    if !evidence {
        let key = intern!(py, "goal_format_retry_used");
        if metadata.contains(key)? && !flag(metadata, "goal_format_retry_used", false)? {
            return Ok(false);
        }
        metadata.set_item(key, true)?;
        return Ok(true);
    }
    // Pre-counter receipts record only whether the first retry was consumed.
    let count = dict_field!(metadata, "tool_evidence_retry_count");
    let used = if count.is_none() {
        u8::from(dict_field!(metadata, "tool_evidence_retry_used").is_truthy()?)
    } else if count.is_exact_instance_of::<PyInt>() && count.ge(0)? && count.lt(2)? {
        count.extract::<u8>()?
    } else {
        return Ok(false);
    };
    metadata.set_item("tool_evidence_retry_count", used + 1)?;
    metadata.set_item("tool_evidence_retry_used", true)?;
    Ok(true)
}

#[derive(Default)]
#[pyclass(module = "xcagi_core")]
struct AgentTurn {
    thread: String,
    #[pyo3(get)]
    turn_id: String,
    #[pyo3(get)]
    readback: bool,
    messages: TurnMessages,
}

#[pymethods]
impl AgentTurn {
    #[new]
    fn new(thread: String) -> Self {
        Self {
            thread,
            ..Self::default()
        }
    }

    /// Check the lease before scope validation, except for high-rate deltas.
    /// A pending readback can only finish an item already visible in the ledger
    /// or an agent message whose delta arrived on this exact turn.
    fn observe<'py>(
        &mut self,
        event: &Row<'py>,
        refresh: &Obj<'_>,
        prior: &Obj<'_>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<Obj<'py>> {
        let method = dict_field!(event, "method");
        let name = method.extract::<&str>().unwrap_or_default();
        const DELTA: &str = "item/agentMessage/delta";
        if !matches!(
            name,
            DELTA | "item/reasoning/textDelta" | "item/reasoning/summaryTextDelta"
        ) {
            refresh.call0()?;
        }
        let reject = |code: &str, msg: &str| error.call1((code, msg)).map(PyErr::from_value);
        if !dict_field!(event, "thread_id").eq(&self.thread)? {
            return Err(reject("binding_conflict", "运行事件不属于当前会话")?);
        }
        let id = dict_field!(event, "turn_id");
        if id.is_truthy()? {
            let string = id.str()?;
            let value = string.to_str()?;
            if self.turn_id.is_empty() {
                self.turn_id = value.to_owned();
            } else if !value.is_empty() && value != self.turn_id {
                return Err(reject("binding_conflict", "运行事件不属于当前轮次")?);
            }
        }
        let payload = object(dict_field!(event, "payload"))?;
        if self.readback {
            let item = object(dict_field!(&payload, "item"))?;
            let mut id = dict_field!(&item, "id");
            if !id.is_truthy()? {
                id = dict_field!(event, "item_id");
            }
            let invalid = || reject("runtime_event_conflict", "终态后仅允许原生已观察条目回读");
            let identity = id.extract::<&str>().unwrap_or_default();
            if identity.is_empty() {
                return Err(invalid()?);
            }
            let (known, terminal): (bool, bool) =
                prior.call1((&self.turn_id, &id, &item))?.extract()?;
            let pending = text(&item, "type", "agentMessage")? && self.messages.pending(identity);
            if !terminal
                || !(known || pending)
                || name != "item/completed"
                || !text(event, "observation_source", "native_snapshot")?
            {
                return Err(invalid()?);
            }
        }
        if name == DELTA {
            let mut id = dict_field!(event, "item_id");
            if !id.is_truthy()? {
                id = dict_field!(&payload, "itemId");
            }
            self.messages.delta(if id.is_truthy()? {
                id.extract()?
            } else {
                "message"
            });
        }
        Ok(method)
    }

    /// Lifecycle validation has already bound the full item digest, including
    /// its private text and phase. Use only the committed identity and status.
    fn commit(&mut self, event: &Row<'_>, receipt: &Row<'_>) -> PyResult<()> {
        match dict_field!(event, "method").extract::<&str>()? {
            "turn/completed" => {
                self.readback = text(receipt, "status", "completed")?
                    && flag(event, "terminal_readback_pending", true)?;
            }
            "item/completed" if text(receipt, "item_type", "agentMessage")? => {
                let item = event.as_any().get_item("payload")?.get_item("item")?;
                let item = item.cast::<PyDict>()?;
                let value = dict_field!(item, "text");
                let content = if value.is_truthy()? {
                    value.str()?
                } else {
                    intern!(event.py(), "").clone()
                };
                self.messages.complete(
                    receipt.as_any().get_item("item_id")?.extract()?,
                    content.to_str()?,
                    dict_field!(item, "phase").extract()?,
                    text(receipt, "status", "completed")?,
                );
            }
            _ => (),
        }
        Ok(())
    }

    fn response(&self) -> Option<&str> {
        (!self.messages.unsettled()).then(|| self.messages.response())
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(native_terminal_observed, m)?)?;
    m.add_function(wrap_pyfunction!(native_item_completion_missing, m)?)?;
    m.add_function(wrap_pyfunction!(native_attempt_unsettled, m)?)?;
    m.add_class::<AgentTurn>()?;
    m.add_function(wrap_pyfunction!(reserve_turn_retry, m)?)
}
