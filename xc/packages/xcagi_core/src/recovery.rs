//! Codex v2 notifications may carry both flat and nested identifiers.
//! Validate the complete envelope before assigning the authenticated scope.
use super::{observation_status, TurnItems};
use crate::context::View;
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

/// Transport observations do not commit business effects. The durable ledger
/// still has to accept each item before an AgentTurn can use its contents.
#[derive(Debug, PartialEq)]
pub enum Notice<V> {
    DuplicateStart,
    InvalidType,
    Event {
        item: Option<V>,
        pending: Option<bool>,
    },
    Rejected(&'static str),
}

fn ident<V: View>(value: &Option<V>) -> Option<&str> {
    value.as_ref().map(|v| v.string().unwrap_or_default())
}

fn nested_id<V: View>(row: &Option<V>) -> Result<Option<V>, V::Error> {
    row.as_ref().map(|v| v.field("id")).transpose()
}

struct Fields<V> {
    thread: V,
    record: Option<V>,
    item: Option<V>,
    turns: [Option<V>; 2],
    items: [Option<V>; 2],
}

impl<V: View> Fields<V> {
    fn parse(payload: &V) -> Result<Self, V::Error> {
        let record = payload.get("turn")?;
        let item = payload.get("item")?;
        Ok(Self {
            thread: payload.field("threadId")?,
            turns: [payload.get("turnId")?, nested_id(&record)?],
            items: [payload.get("itemId")?, nested_id(&item)?],
            record,
            item,
        })
    }
    fn scope<'a>(&'a self, thread: &str, turn: &'a str) -> Result<&'a str, &'static str> {
        notice_turn(
            thread,
            turn,
            self.thread.string(),
            self.turns.each_ref().map(ident),
            self.items.each_ref().map(ident),
        )
    }
}

/// Both transports consume the same scoped Codex v2 event. The item identity
/// is borrowed from the input, never taken from an unverified replacement.
pub fn project<V: View>(
    thread: &str,
    turn: &str,
    observations: &mut TurnItems,
    method: &str,
    payload: &V,
) -> Result<Notice<V>, V::Error> {
    const INVALID: &str = "xiaox_invalid_event";
    let fields = Fields::parse(payload)?;
    if let Err(code) = fields.scope(thread, turn) {
        return Ok(Notice::Rejected(code));
    }
    if method == "turn/started" {
        return Ok(Notice::DuplicateStart);
    }
    let Fields {
        record,
        item,
        items: [flat, nested],
        ..
    } = fields;
    let identity = nested.or(flat);
    let mut pending = None;
    if method == "turn/completed" {
        let Some(record) = record else {
            return Ok(Notice::InvalidType);
        };
        let status = record.field("status")?;
        let Some(status) = status.string() else {
            return Ok(Notice::InvalidType);
        };
        if !crate::TURN_ENDS.contains(&status) {
            return Ok(Notice::Rejected(INVALID));
        };
        pending = Some(status == "completed" && observations.unsettled());
    }
    if let Some(id) = ident(&identity) {
        match method {
            "item/completed" => {
                observations.finish(id);
            }
            "item/started" => {
                let Some(item) = item else {
                    return Ok(Notice::Rejected(INVALID));
                };
                let kind = item.field("type")?;
                let Some(kind) = kind.string() else {
                    return Ok(Notice::InvalidType);
                };
                observations.start(id, kind);
            }
            "item/agentMessage/delta" => observations.start(id, "agentMessage"),
            _ => {}
        }
    }
    Ok(Notice::Event {
        item: identity,
        pending,
    })
}

pub fn readback<V: View>(
    observations: &TurnItems,
    expected: &str,
    turn: &V,
) -> Result<Vec<usize>, V::Error> {
    if !observations.unsettled()
        || turn.field("id")?.string() != Some(expected)
        || turn.field("status")?.string() != Some("completed")
        || turn.field("itemsView")?.string() != Some("full")
    {
        return Ok(vec![]);
    }
    let mut filter = Readback::new(observations);
    let mut index = 0;
    turn.field("items")?.any(|row| {
        filter.observe(
            index,
            row.field("id")?.string().unwrap_or_default(),
            row.field("type")?.string().unwrap_or_default(),
            ident(&row.get("status")?),
            row.field("text")?.is_string(),
        );
        index += 1;
        Ok(false)
    })?;
    Ok(filter.indices())
}

#[test]
fn an_interrupted_tool_is_observed_but_only_a_unique_final_item_can_settle_it() {
    use serde_json::json;
    let mut items = TurnItems::default();
    let mut event = json!({"threadId":"other","turnId":"a","item":{"id":"x","type":"mcpToolCall"}});
    assert_eq!(
        project("t", "a", &mut items, "item/started", &&event).unwrap(),
        Notice::Rejected("xiaox_scope_mismatch")
    );
    assert!(!items.unsettled());
    event["threadId"] = json!("t");
    project("t", "a", &mut items, "item/started", &&event).unwrap();
    let mut row = json!({"id":"a","status":"completed","itemsView":"full","items":[{"id":"x","type":"mcpToolCall","status":"completed"}]});
    let end = json!({"threadId":"t","turn":row});
    assert_eq!(
        project("t", "a", &mut items, "turn/completed", &&end).unwrap(),
        Notice::Event {
            item: None,
            pending: Some(true)
        }
    );
    assert_eq!(readback(&items, "a", &&row).unwrap(), [0]);
    let duplicate = row["items"][0].clone();
    row["items"].as_array_mut().unwrap().push(duplicate);
    assert!(readback(&items, "a", &&row).unwrap().is_empty());
    assert!(items.unsettled());
}

/// Codex v2 reports ContextCompaction as an item, separately from the
/// start acknowledgement. Only a successful terminal for that turn commits it.
#[cfg_attr(feature = "python", pyo3::pyclass(module = "xcagi_core"))]
pub struct Compaction {
    thread: String,
    turn: String,
    item: String,
    done: bool,
}

impl Compaction {
    pub fn new(thread: String) -> Self {
        Self {
            thread,
            turn: String::new(),
            item: String::new(),
            done: false,
        }
    }

    pub fn accept<V: View>(
        &mut self,
        method: &str,
        payload: &V,
    ) -> Result<Result<bool, &'static str>, V::Error> {
        const INVALID: &str = "xiaox_invalid_event";
        let fields = Fields::parse(payload)?;
        if self.done || self.thread.trim().is_empty() {
            return Ok(Err(INVALID));
        }
        match fields.scope(&self.thread, &self.turn) {
            Err(code) => return Ok(Err(code)),
            Ok(id) if self.turn.is_empty() => self.turn = id.to_owned(),
            _ => {}
        }
        if method == "item/completed" {
            let Some(row) = fields.item.filter(View::is_object) else {
                return Ok(Err(INVALID));
            };
            if row.field("type")?.string() == Some("contextCompaction") {
                let value = row.field("id")?;
                let Some(id) = value.string() else {
                    return Ok(Err(INVALID));
                };
                if id.chars().count() > 256 || (!self.item.is_empty() && self.item != id) {
                    return Ok(Err(INVALID));
                }
                id.clone_into(&mut self.item);
            }
        } else if method == "turn/completed" {
            let Some(row) = fields.record.filter(View::is_object) else {
                return Ok(Err(INVALID));
            };
            if self.item.is_empty() || row.field("status")?.string() != Some("completed") {
                return Ok(Err("xiaox_compaction_failed"));
            }
            self.done = true;
        }
        Ok(Ok(self.done))
    }

    pub fn receipt(&self) -> Option<[(&'static str, &str); 3]> {
        self.done.then_some([
            ("thread_id", &self.thread),
            ("turn_id", &self.turn),
            ("item_id", &self.item),
        ])
    }
}

#[test]
fn compaction_requires_its_own_item_and_final_turn() {
    use serde_json::json;
    let mut state = Compaction::new("t".into());
    let step = json!({"threadId":"t","turnId":"a","item":{"id":"i","type":"contextCompaction"}});
    let end = json!({"threadId":"t","turn":{"id":"a","status":"completed"}});
    assert_eq!(state.accept("item/completed", &&step).unwrap(), Ok(false));
    assert!(state.receipt().is_none());
    assert_eq!(state.accept("turn/completed", &&end).unwrap(), Ok(true));
    assert_eq!(state.receipt().unwrap()[2].1, "i");
    assert!(state.accept("turn/completed", &&end).unwrap().is_err());
}

#[cfg(feature = "python")]
pub(crate) mod python {
    use super::*;
    use pyo3::{
        exceptions::PyValueError,
        intern,
        prelude::*,
        types::{PyDict, PyString},
    };

    #[pyfunction]
    pub fn notice_scope(thread: &str, turn: &str, payload: &Bound<'_, PyDict>) -> PyResult<String> {
        Fields::parse(payload.as_any())?
            .scope(thread, turn)
            .map(str::to_owned)
            .map_err(PyValueError::new_err)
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
        let (item, pending) = match project(
            thread.to_str()?,
            turn.to_str()?,
            &mut observations,
            method.to_str()?,
            payload.as_any(),
        )? {
            Notice::DuplicateStart => return Ok(None),
            Notice::InvalidType => return Err(pyo3::exceptions::PyTypeError::new_err(INVALID)),
            Notice::Rejected(code) => return Err(PyValueError::new_err(code)),
            Notice::Event { item, pending } => (item, pending),
        };
        let py = payload.py();
        let event = PyDict::new(py);
        event.set_item(intern!(py, "method"), method)?;
        event.set_item(intern!(py, "thread_id"), thread)?;
        event.set_item(intern!(py, "turn_id"), turn)?;
        event.set_item(intern!(py, "payload"), payload)?;
        if let Some(item) = item {
            event.set_item(intern!(py, "item_id"), item)?;
        }
        if let Some(pending) = pending {
            event.set_item(intern!(py, "terminal_readback_pending"), pending)?;
        }
        Ok(Some(event))
    }

    #[pymethods]
    impl Compaction {
        #[new]
        fn from_thread(thread: String) -> Self {
            Self::new(thread)
        }

        fn notice<'py>(
            &mut self,
            method: &str,
            payload: &Bound<'py, PyDict>,
        ) -> PyResult<Option<Bound<'py, PyDict>>> {
            use pyo3::types::IntoPyDict;
            self.accept(method, payload.as_any())?
                .map_err(PyValueError::new_err)?;
            self.receipt()
                .map(|receipt| receipt.into_py_dict(payload.py()))
                .transpose()
        }
    }
}
