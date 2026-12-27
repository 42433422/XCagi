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

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(employee_wait, m)?)
}
