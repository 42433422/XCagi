use super::{blocks_follow_up, AgentTurn, Next, Phase, DELTA};
use crate::verification::{flag, text, Row};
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

fn committed_turn<'py>(metadata: &Row<'py>, thread: &str, id: &str) -> PyResult<Option<Obj<'py>>> {
    let attempt = dict_field!(metadata, "runtime_attempt");
    if id.is_empty() || !attempt.is_truthy()? || !field!(&attempt, "turn_id")?.eq(id)? {
        return Ok(None);
    }
    for key in [
        intern!(metadata.py(), "generation"),
        intern!(metadata.py(), "host_attempt"),
    ] {
        let counter = read_field(&attempt, key.as_any())?;
        if !counter.is_exact_instance_of::<PyInt>() || !counter.gt(0)? {
            return Ok(None);
        }
    }
    let Some(turn) = current_turn(metadata)? else {
        return Ok(None);
    };
    Ok((field!(&turn, "thread_id")?.eq(thread)?
        && field!(&turn, "native_status")?.eq("completed")?)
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

#[pymethods]
impl AgentTurn {
    #[new]
    #[pyo3(signature = (thread, limits=None))]
    fn py_new(thread: String, limits: Option<&Row<'_>>) -> PyResult<Self> {
        Ok(match limits {
            Some(limits) => Self::session(
                thread,
                dict_field!(limits, "execution").extract()?,
                dict_field!(limits, "repair").extract()?,
            ),
            None => Self::new(thread),
        })
    }

    #[pyo3(name = "begin")]
    fn py_begin(&mut self, error: &Bound<'_, PyType>) -> PyResult<Option<usize>> {
        match self.begin() {
            Ok(next) => Ok(next),
            Err(code) => Err(PyErr::from_value(
                error.call1((code, "原任务修复轮次预算已耗尽，未确认完成"))?,
            )),
        }
    }

    fn review_channel<'py>(
        &mut self,
        state: &Row<'py>,
        channel: &'py str,
        signature: &Obj<'py>,
        revision: &Obj<'py>,
        facts: &Obj<'py>,
        needs_action: bool,
    ) -> PyResult<Option<String>> {
        let duplicate = dict_field!(state, "last_review_signature").eq(signature)?;
        let same_input = needs_action && dict_field!(state, "input_revision").eq(revision)?;
        let unchanged = same_input
            && crate::verification::child(state, "repair")?.map_or(Ok(false), |repair| {
                dict_field!(&repair, "preserved_receipts").eq(facts)
            })?;
        Ok(self
            .recovery(channel, duplicate, unchanged)
            .map(str::to_owned))
    }

    fn direct_reply(
        &mut self,
        numeric: bool,
        missing_file: bool,
        evidence: bool,
        raw_sql: bool,
        reserve: &Obj<'_>,
    ) -> PyResult<&'static str> {
        self.direct(numeric, missing_file, evidence, raw_sql, |e| {
            reserve.call1((e,))?.is_truthy()
        })
    }

    fn compensation<'py>(
        &mut self,
        review: &Row<'py>,
        read: &Obj<'py>,
    ) -> PyResult<Option<Obj<'py>>> {
        self.compensate(
            dict_field!(review, "status").extract().unwrap_or_default(),
            || {
                let feedback = read.call0()?;
                Ok((!feedback.is_none()).then_some(feedback))
            },
        )
    }

    #[getter]
    fn get_turn_id(&self) -> &str {
        self.turn_id()
    }

    #[getter]
    fn get_readback(&self) -> bool {
        self.phase() == &Phase::Readback
    }

    /// Check the lease before scope validation, except for high-rate deltas.
    /// A pending readback can only finish an item already visible in the ledger
    /// or an agent message whose delta arrived on this exact turn.
    fn observe<'py>(
        &mut self,
        event: &Row<'py>,
        refresh: &Obj<'_>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<Obj<'py>> {
        let method = dict_field!(event, "method");
        let name = method.extract::<&str>().unwrap_or_default();

        let lease = Self::needs_lease(name)
            .then(|| refresh.call0())
            .transpose()?;
        let reject = |code: &str, msg: &str| error.call1((code, msg)).map(PyErr::from_value);
        let thread = dict_field!(event, "thread_id");
        let id = dict_field!(event, "turn_id");
        let value = if id.is_truthy()? {
            Some(id.str()?)
        } else {
            None
        };
        let Some(thread) = thread.extract::<&str>().ok() else {
            return Err(reject("binding_conflict", "运行事件不属于当前会话")?);
        };
        if let Err(message) = self.bind(
            thread,
            value
                .as_ref()
                .map(|s| s.to_str())
                .transpose()?
                .unwrap_or_default(),
        ) {
            return Err(reject("binding_conflict", message)?);
        }
        let payload = object(dict_field!(event, "payload"))?;
        if self.get_readback() {
            let item = object(dict_field!(&payload, "item"))?;
            let mut id = dict_field!(&item, "id");
            if !id.is_truthy()? {
                id = dict_field!(event, "item_id");
            }
            let invalid = || reject("runtime_event_conflict", "终态后仅允许原生已观察条目回读");
            let identity = id.extract::<&str>().unwrap_or_default();
            let kind = dict_field!(&item, "type");
            let Ok(kind) = kind.extract::<&str>() else {
                return Err(invalid()?);
            };
            let status = item.get_item("status")?;
            let Ok(status) = status.as_ref().map(|s| s.extract::<&str>()).transpose() else {
                return Err(invalid()?);
            };
            if identity.is_empty() || !text(event, "observation_source", "native_snapshot")? {
                return Err(invalid()?);
            }
            // Use the authenticated lease snapshot. Do not issue another
            // read between authorization and checking the original item.
            let Some(lease) = lease else {
                return Err(invalid()?);
            };
            let Some(turn) = committed_turn(lease.cast()?, &self.thread, self.turn_id())? else {
                return Err(invalid()?);
            };
            let items = field!(&turn, "items")?;
            let previous = read_field(&items, &id)?;
            let previous = if previous.is_truthy()? {
                field!(&previous, "type")?
            } else {
                previous
            };
            if !self.accepts_snapshot(
                name,
                identity,
                kind,
                status,
                previous.extract::<&str>().ok(),
            ) {
                return Err(invalid()?);
            }
        }
        if name == DELTA {
            let mut id = dict_field!(event, "item_id");
            if !id.is_truthy()? {
                id = dict_field!(&payload, "itemId");
            }
            self.delta(if id.is_truthy()? {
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
                self.terminal(
                    dict_field!(receipt, "status").extract()?,
                    flag(event, "terminal_readback_pending", true)?,
                );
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
                self.commit_message(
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

    #[pyo3(name = "response")]
    fn py_response(&mut self, metadata: &Row<'_>) -> PyResult<Option<&str>> {
        let Some(turn) = committed_turn(metadata, &self.thread, self.turn_id())? else {
            return Ok(None);
        };
        Ok(self.finish(!missing_items(&turn)?))
    }

    /// As in Codex handle_turn_complete, errors belong to their original turn.
    /// Only explicit qualification evidence may precede the final trajectory row.
    #[staticmethod]
    fn failure_event<'py>(result: &Row<'py>, qualification: bool) -> PyResult<Option<Obj<'py>>> {
        if !text(result, "execution_state", "failed")?
            || dict_field!(result, "reconciliation_required").is_truthy()?
        {
            return Ok(None);
        }
        if qualification {
            if dict_field!(result, "error_code")
                .extract::<&str>()
                .ok()
                .and_then(crate::run_result::budget_message)
                .is_some()
            {
                return Ok(None);
            }
        } else if !text(result, "failure_stage", "runtime")?
            || !text(result, "failure_kind", "failed")?
        {
            return Ok(None);
        }
        let log = dict_field!(result, "trajectory");
        if !log.is_truthy()? {
            return Ok(None);
        }
        let turn = dict_field!(result, "turn_id");
        let limit = if qualification { log.len()? } else { 1 };
        for i in 1..=limit {
            let event = log.get_item(-(i as isize))?;
            if field!(&event, "event")?.eq("turn/completed")?
                && field!(&event, "turn_id")?.eq(&turn)?
                && if qualification {
                    matches!(
                        field!(&event, "native_error_code")?.extract::<&str>(),
                        Ok("model_capability_unverified" | "qualification_host_changed")
                    )
                } else {
                    field!(&event, "status")?.eq("failed")?
                        && field!(&event, "native_error_kind")?.is_truthy()?
                }
            {
                return Ok(Some(event));
            }
        }
        Ok(None)
    }

    /// An answer cannot consume a separate approval or authorization.
    #[staticmethod]
    fn continuation(status: &str, answering: bool) -> Option<bool> {
        match status {
            "waiting_approval" | "waiting_auth" => (!answering).then_some(true),
            "waiting_user" | "waiting_input" => Some(true),
            _ => Some(false),
        }
    }

    /// Query the existing request ledger and child receipt grammar directly.
    /// Unknown effects take precedence even over a pending user correction.
    fn follow_up<'py>(
        &mut self,
        progress: &Row<'py>,
        rows: &Obj<'py>,
        steps: &Obj<'py>,
        hierarchy: &Obj<'py>,
    ) -> PyResult<(&'static str, bool, Option<Obj<'py>>)> {
        let window = dict_field!(progress, "user_feedback_window");
        let feedback = window.is_truthy()? && field!(&window, "received")?.is_truthy()?;
        let mut held = crate::request::model_unsettled(progress, false)?
            || !crate::run_result::runtime_budget_stop_reason(Some(progress))?.is_empty()
            || dict_field!(progress, "waiting_input").is_truthy()?;
        if !held {
            for row in rows.try_iter()? {
                let row = row?.cast_into::<PyDict>()?;
                let Some(receipt) = crate::verification::child(&row, "receipt")? else {
                    held = true;
                    break;
                };
                let state =
                    crate::runtime_receipts::receipt_agreement(&row, &receipt, false, Some(steps))?;
                if state
                    .as_ref()
                    .and_then(|s| s.extract::<&str>().ok())
                    .is_none_or(blocks_follow_up)
                {
                    held = true;
                    break;
                }
            }
        }
        Ok(match self.next_turn(feedback, held) {
            Next::Hold => ("hold", feedback, None),
            Next::Resume => ("resume", true, None),
            Next::Review => {
                let tree = hierarchy.call0()?;
                if tree.is_truthy()? {
                    self.recovery("hierarchy_incomplete", false, false);
                    ("hierarchy_incomplete", true, Some(tree))
                } else {
                    ("review", false, None)
                }
            }
        })
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(native_terminal_observed, m)?)?;
    m.add_function(wrap_pyfunction!(native_item_completion_missing, m)?)?;
    m.add_function(wrap_pyfunction!(native_attempt_unsettled, m)?)?;
    m.add_class::<AgentTurn>()?;
    m.add_function(wrap_pyfunction!(reserve_turn_retry, m)?)
}
