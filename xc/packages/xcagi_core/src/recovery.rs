//! Codex v2 notifications may carry both flat and nested identifiers.
//! Validate the complete envelope before assigning the authenticated scope.
use super::{observation_status, TurnItems};
use std::collections::{hash_map::Entry, HashMap};

pub fn notice_turn<'a>(
    thread: &str,
    expected: &'a str,
    actual: Option<&str>,
    turns: [Option<&'a str>; 2],
    items: [Option<&str>; 2],
) -> Result<&'a str, &'static str> {
    const INVALID: &str = "xiaox_invalid_event";
    const FOREIGN: &str = "xiaox_scope_mismatch";
    if actual != Some(thread) {
        return Err(FOREIGN);
    }
    // Match str.strip(), including the four information separators.
    let blank = |id: &str| {
        id.chars()
            .all(|c| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
    };
    let turn = turns[0].or(turns[1]).ok_or(INVALID)?;
    if turns.into_iter().flatten().any(blank) {
        return Err(INVALID);
    }
    if (!expected.is_empty() && expected != turn)
        || turns.into_iter().flatten().any(|id| id != turn)
    {
        return Err(FOREIGN);
    }
    if items.into_iter().flatten().any(blank) || matches!(items, [Some(a), Some(b)] if a != b) {
        return Err(INVALID);
    }
    Ok(turn)
}

/// Read-only selection. Even a malformed second occurrence invalidates the
/// original. Only the consumer can advance delivery, one accepted item at a time.
pub struct Readback<'a> {
    observations: &'a TurnItems,
    seen: HashMap<&'a str, usize>,
    selected: Vec<Option<usize>>,
}

impl<'a> Readback<'a> {
    pub fn new(observations: &'a TurnItems) -> Self {
        let capacity = observations.pending.len();
        Self {
            observations,
            seen: HashMap::with_capacity(capacity),
            selected: Vec::with_capacity(capacity),
        }
    }

    pub fn observe(
        &mut self,
        index: usize,
        id: &str,
        kind: &str,
        status: Option<&str>,
        has_text: bool,
    ) {
        let Some((id, expected)) = self.observations.pending.get_key_value(id) else {
            return;
        };
        match self.seen.entry(id) {
            Entry::Occupied(first) => self.selected[*first.get()] = None,
            Entry::Vacant(slot) => {
                slot.insert(self.selected.len());
                let valid = expected == kind
                    && (kind != "agentMessage" || has_text)
                    && observation_status(kind, false, status).is_some();
                self.selected.push(valid.then_some(index));
            }
        }
    }

    pub fn indices(self) -> Vec<usize> {
        self.selected.into_iter().flatten().collect()
    }
}

#[cfg(feature = "python")]
pub(crate) mod python {
    use super::*;
    use pyo3::{
        exceptions::PyValueError,
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString},
    };

    // Preserve the distinction between an omitted status and a malformed
    // present value (including null). Never deserialize private message bodies.
    fn text<'a>(value: &'a Option<Bound<'_, PyAny>>) -> Option<&'a str> {
        value
            .as_ref()
            .map(|v| v.extract::<&str>().unwrap_or_default())
    }

    macro_rules! field {
        ($obj:expr, $key:literal) => {
            text(&$obj.get_item(intern!($obj.py(), $key))?)
        };
    }

    fn scoped<'py, T>(
        thread: &str,
        turn: &str,
        payload: &Bound<'py, PyDict>,
        project: impl FnOnce(&str) -> T,
    ) -> PyResult<T> {
        let py = payload.py();
        let nested = |key: &Bound<'py, PyString>| -> PyResult<_> {
            let Some(value) = payload.get_item(key)? else {
                return Ok(None);
            };
            Ok(Some(match value.cast::<PyDict>() {
                Ok(row) => dict_field!(row, "id"),
                Err(_) => py.None().into_bound(py),
            }))
        };
        notice_turn(
            thread,
            turn,
            field!(payload, "threadId"),
            [
                field!(payload, "turnId"),
                text(&nested(intern!(py, "turn"))?),
            ],
            [
                field!(payload, "itemId"),
                text(&nested(intern!(py, "item"))?),
            ],
        )
        .map(project)
        .map_err(PyValueError::new_err)
    }

    #[pyfunction]
    pub fn notice_scope(thread: &str, turn: &str, payload: &Bound<'_, PyDict>) -> PyResult<String> {
        scoped(thread, turn, payload, str::to_owned)
    }

    const INVALID: &str = "xiaox_invalid_event";

    // Keep the original decoded payload. No JSON round-trip or copies of tool output.
    #[pyfunction]
    pub fn project_notice<'py>(
        thread: &Bound<'py, PyString>,
        turn: &Bound<'py, PyString>,
        mut observations: PyRefMut<'py, TurnItems>,
        method: &Bound<'py, PyString>,
        payload: &Bound<'py, PyDict>,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        scoped(thread.to_str()?, turn.to_str()?, payload, |_| ())?;
        let name = method.to_str()?;
        if name == "turn/started" {
            return Ok(None);
        }
        let py = payload.py();
        let event = PyDict::new(py);
        event.set_item(intern!(py, "method"), method)?;
        event.set_item(intern!(py, "thread_id"), thread)?;
        event.set_item(intern!(py, "turn_id"), turn)?;
        event.set_item(intern!(py, "payload"), payload)?;
        let item = dict_field!(payload, "item");
        let row = item.cast::<PyDict>().ok();
        let identity = match row {
            Some(item) => item.get_item(intern!(py, "id"))?,
            None => payload.get_item(intern!(py, "itemId"))?,
        };
        if let Some(identity) = identity {
            event.set_item(intern!(py, "item_id"), &identity)?;
            let id = identity.extract::<&str>()?;
            match name {
                "item/completed" => {
                    observations.finish(id);
                }
                "item/started" => observations.start(
                    id,
                    dict_field!(row.ok_or_else(|| PyValueError::new_err(INVALID))?, "type")
                        .extract()?,
                ),
                "item/agentMessage/delta" => observations.start(id, "agentMessage"),
                _ => {}
            }
        }
        if name == "turn/completed" {
            let value = dict_field!(payload, "turn");
            let record = value.cast::<PyDict>()?;
            let status = dict_field!(record, "status");
            let status: &str = status.extract()?;
            if !crate::TURN_ENDS.contains(&status) {
                return Err(PyValueError::new_err(INVALID));
            }
            event.set_item(
                intern!(py, "terminal_readback_pending"),
                status == "completed" && observations.unsettled(),
            )?;
        }
        Ok(Some(event))
    }

    #[pyfunction]
    pub fn compact_notice(
        thread: &str,
        expected: &str,
        mut item: String,
        method: &str,
        payload: &Bound<'_, PyDict>,
    ) -> PyResult<(String, String, bool)> {
        let turn = notice_scope(thread, expected, payload)?;
        let done = method == "turn/completed";
        if method == "item/completed" {
            let value = dict_field!(payload, "item");
            let row = value.cast::<PyDict>()?;
            if field!(row, "type") == Some("contextCompaction") {
                let id = dict_field!(row, "id");
                let id: &str = id.extract()?;
                if id.chars().count() > 256 || (!item.is_empty() && item != id) {
                    return Err(PyValueError::new_err(INVALID));
                }
                item = id.to_owned();
            }
        }
        if done {
            let value = dict_field!(payload, "turn");
            if item.is_empty() || field!(value.cast::<PyDict>()?, "status") != Some("completed") {
                return Err(PyValueError::new_err("xiaox_compaction_failed"));
            }
        }
        Ok((turn, item, done))
    }

    pub fn indices(
        observations: &TurnItems,
        expected: &str,
        turn: &Bound<'_, PyDict>,
    ) -> PyResult<Vec<usize>> {
        if !observations.unsettled()
            || field!(turn, "id") != Some(expected)
            || field!(turn, "status") != Some("completed")
            || field!(turn, "itemsView") != Some("full")
        {
            return Ok(vec![]);
        }
        let Some(items) = turn.get_item("items")? else {
            return Ok(vec![]);
        };
        let Ok(items) = items.cast::<PyList>() else {
            return Ok(vec![]);
        };
        let mut filter = Readback::new(observations);
        for (i, row) in items.iter().enumerate() {
            let Ok(row) = row.cast::<PyDict>() else {
                continue;
            };
            filter.observe(
                i,
                field!(row, "id").unwrap_or_default(),
                field!(row, "type").unwrap_or_default(),
                field!(row, "status"),
                row.get_item(intern!(row.py(), "text"))?
                    .is_some_and(|v| v.is_instance_of::<PyString>()),
            );
        }
        Ok(filter.indices())
    }
}
