//! Codex wait completion signals activity. Only bound XCAGI receipts can
//! complete a handoff. Observing them never schedules or retries a child.
use crate::plan::PlanGraph;
use indexmap::IndexSet;
#[cfg(feature = "python")]
use pyo3::prelude::*;
use std::collections::HashSet;

pub type Receipt = (String, Vec<String>, String, bool);

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_wait(mut steps: Vec<Receipt>, status: &str) -> (HashSet<String>, bool, bool) {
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
    drop(index);
    let Ok(order) = graph.order() else {
        return (accepted, false, false);
    };
    for i in order {
        let (id, parents, state, verified) = &mut steps[i];
        if state == "completed" && *verified && parents.iter().all(|p| accepted.contains(p)) {
            accepted.insert(std::mem::take(id));
        } else if !matches!(state.as_str(), "pending" | "waiting_user") {
            waiting = false;
        }
    }
    let complete = status == "completed" && accepted.len() == steps.len();
    (accepted, complete, waiting)
}

/// A selected set is not an independent verdict on the parent goal.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_wait_summary(receipts: Vec<(String, bool)>) -> (&'static str, usize) {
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

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(employee_wait_summary, m)?)?;
    m.add_function(wrap_pyfunction!(employee_wait, m)?)
}

#[test]
fn downstream_waits_for_verified_parents() {
    let item =
        |name: &str, parents, verified| (name.to_owned(), parents, "completed".into(), verified);
    for accepted in [false, true] {
        let work = vec![
            item("report", vec!["sales".into()], true),
            item("sales", vec![], accepted),
        ];
        let (completed, done, waiting) = employee_wait(work, "completed");
        assert_eq!(
            (completed.len(), done, waiting),
            (if accepted { 2 } else { 0 }, accepted, false)
        );
        assert_eq!(
            employee_wait_summary(vec![("completed".into(), accepted)]),
            if accepted {
                ("completed", 1)
            } else {
                ("unknown", 0)
            }
        );
    }
}
