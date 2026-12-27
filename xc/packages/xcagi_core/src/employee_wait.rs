//! Codex wait completion signals activity. Only bound XCAGI receipts can
//! complete a handoff. Observing them never schedules or retries a child.
use crate::plan::PlanGraph;
use indexmap::IndexSet;
use pyo3::prelude::*;
use std::collections::HashSet;

type Receipt = (String, Vec<String>, String, bool);

#[pyfunction]
fn employee_wait(steps: Vec<Receipt>, status: &str) -> (HashSet<String>, bool, bool) {
    let mut accepted = HashSet::new();
    let index: IndexSet<_> = steps.iter().map(|row| row.0.as_str()).collect();
    if steps.is_empty() || index.len() != steps.len() {
        return (accepted, false, false);
    }
    let mut graph = PlanGraph::new(steps.len());
    let mut waiting = status == "waiting_user";
    for (i, (_, parents, _, _)) in steps.iter().enumerate() {
        for parent in parents {
            if let Some(p) = index.get_index_of(parent.as_str()) {
                graph.depend(i, p);
            } else {
                waiting = false;
            }
        }
    }
    let Ok(order) = graph.order() else {
        return (accepted, false, false);
    };
    for i in order {
        let (id, parents, state, verified) = &steps[i];
        if state == "completed" && *verified && parents.iter().all(|p| accepted.contains(p)) {
            accepted.insert(id.clone());
        } else if !matches!(state.as_str(), "pending" | "waiting_user") {
            waiting = false;
        }
    }
    let complete = status == "completed" && accepted.len() == steps.len();
    (accepted, complete, waiting)
}

/// A selected set is not an independent verdict on the parent goal.
#[pyfunction]
fn employee_wait_summary(receipts: Vec<(String, bool)>) -> (&'static str, usize) {
    let mut verified = 0;
    let states = receipts
        .into_iter()
        .map(|(state, accepted)| match state.as_str() {
            "completed" if accepted => {
                verified += 1;
                state
            }
            "running" | "queued" | "paused" | "failed" | "cancelled" => state,
            "waiting_user" | "waiting" | "blocked" => "waiting".into(),
            "planning" | "retrying" => "running".into(),
            _ => "unknown".into(),
        })
        .collect();
    (
        crate::dispatch::execution_rollup(states, false).unwrap_or("unknown"),
        verified,
    )
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(employee_wait_summary, m)?)?;
    m.add_function(wrap_pyfunction!(employee_wait, m)?)
}
