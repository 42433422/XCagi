//! Codex rollout_reconstruction associates late completions with the original turn.
//! XCAGI checks that turn under its owning thread and the SQL event sequence.
use crate::{
    context::View,
    lifecycle::{ObservationTurn, PROTOCOL},
};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyInt, PyList, PyString},
};
use std::collections::HashMap;
type Obj<'p> = Bound<'p, PyAny>;
type Replay<'p> = (usize, usize, bool, Vec<(&'static str, Obj<'p>)>);

#[pyfunction]
fn replay_observations<'p>(
    run: &Obj<'p>,
    context: &Obj<'p>,
    protocol: &Obj<'p>,
    envelope_key: &Obj<'p>,
) -> PyResult<Replay<'p>> {
    let py = run.py();
    let raw = run.getattr("events")?;
    let events = raw.cast::<PyList>()?;
    let owner = run.getattr("run_id")?;
    let ids = PyDict::new(py);
    for row in events.iter() {
        ids.set_item(row.getattr(intern!(py, "event_id"))?, false)?;
    }
    let items = PyDict::new(py);
    let mut turns: HashMap<_, ObservationTurn> = HashMap::new();
    let mut closed = HashMap::new();
    let mut executing = String::new();
    let mut witnessed = false;
    let mut missing = Vec::new();
    let mut previous = PyString::new(py, "").into_any();
    let mut findings = Vec::new();
    let mut observed = 0;
    for (index, event) in events.iter().enumerate() {
        let id = event.getattr(intern!(py, "event_id"))?;
        let mut fail = |code| findings.push((code, id.clone()));
        if ids.get_item(&id)?.is_some_and(|v| v.is_true()) {
            fail("event_duplicate");
        }
        ids.set_item(&id, true)?;
        let prior = std::mem::replace(&mut previous, id.clone());
        let data = event.getattr(intern!(py, "data"))?;
        let name = event.getattr(intern!(py, "event_type"))?;
        let kind = name.string().unwrap_or_default();
        let native =
            data.field("native_key")?.truthy()? || data.field("protocol")?.equals(PROTOCOL)?;
        let thread = data.field("thread_id")?;
        let turn = data.field("turn_id")?;
        let key = || -> PyResult<_> { Ok((thread.str()?.to_string(), turn.str()?.to_string())) };
        // Count host boundaries even for events written before the observation protocol.
        match kind {
            "runtime.xiaox.started" => {
                executing.clear();
                if thread.truthy()? {
                    executing = thread.str()?.to_string();
                }
                witnessed = false;
            }
            "runtime.xiaox.turn.started" if native && thread.eq(executing.as_str())? => {
                witnessed = true
            }
            "runtime.xiaox.finished" => {
                let completed = data.field("runtime_status")?.equals("completed")?;
                closed.insert(key()?, completed);
                if !executing.is_empty() && completed && !witnessed {
                    missing.push(("native_round_evidence_missing", id.clone()));
                }
                executing.clear();
            }
            _ => {}
        }
        let envelope = match data.cast::<PyDict>()?.get_item(envelope_key)? {
            Some(value) if !value.is_none() && !value.is_object() => {
                fail("observation_envelope_invalid");
                continue;
            }
            Some(value) => value,
            None => data.field("observation")?,
        };
        if !envelope.field("protocol")?.eq(protocol)? {
            continue;
        }
        observed += 1;
        let sequence = envelope.field("sequence")?;
        let stored = event.getattr(intern!(py, "sequence"))?;
        if !sequence.is_exact_instance_of::<PyInt>() || sequence.ne(index + 1)? {
            fail("event_sequence_discontinuous");
        }
        if stored.truthy()? && stored.ne(&sequence)? {
            fail("event_sequence_discontinuous");
        }
        let linked = envelope.field("previous_event_id")?;
        if linked.ne(prior)? {
            fail(if ids.contains(linked)? {
                "event_out_of_order"
            } else {
                "event_missing"
            });
        }
        let mut foreign = event.getattr(intern!(py, "run_id"))?.ne(&owner)?;
        for field in ["run_id", "trace_id", "task_id"] {
            foreign = foreign || data.field(field)?.ne(context.get_item(field)?)?;
        }
        if foreign {
            fail("event_correlation_broken")
        }
        if !native {
            continue;
        }
        if !thread.truthy()? || !turn.truthy()? {
            fail("native_identity_missing")
        }
        let item = match kind {
            "runtime.xiaox.item.started" | "runtime.xiaox.item.completed" => {
                let args = (data.get_item("item_id")?, items.len());
                items
                    .call_method1(intern!(py, "setdefault"), args)?
                    .extract()?
            }
            _ => 0,
        };
        let status = data.field("status")?;
        let interrupted = matches!(status.string(), Some("interrupted" | "failed"));
        let history = turns.entry(key()?).or_default();
        for code in history.advance(kind, item, interrupted) {
            fail(code)
        }
    }
    let state = run.getattr("metadata")?.field("loop_observation")?;
    if let Some(conflicts) = state.get("identity_conflicts")? {
        for id in conflicts.try_iter()? {
            findings.push(("native_identity_conflict", id?))
        }
    }
    let checkpoint = state.field("checkpoint")?;
    let count = checkpoint.field("event_count")?;
    let mut fail = |code| findings.push((code, PyString::new(py, "").into_any()));
    if !checkpoint.is_none() && !checkpoint.is_object() {
        fail("checkpoint_invalid")
    }
    if count.is_exact_instance_of::<PyInt>() {
        let n = count.extract::<usize>().unwrap_or_default();
        let last = checkpoint.field("last_event_id")?;
        if n == 0 || n > events.len() || events.get_item(n - 1)?.getattr("event_id")?.ne(last)? {
            fail("checkpoint_evidence_missing");
        }
    }
    let mut complete = observed > 0 && observed == events.len();
    for (key, turn) in &turns {
        if !turn.complete() {
            complete = false;
            if closed.get(key) == Some(&true) {
                fail("turn_completion_missing")
            }
        }
    }
    findings.extend(missing);
    Ok((observed, turns.len(), complete, findings))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(replay_observations, m)?)
}
