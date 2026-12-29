//! Codex wait completion signals activity. Only bound XCAGI receipts can
//! complete a handoff. Observing them never schedules or retries a child.
use crate::plan::PlanGraph;
use indexmap::IndexSet;
#[cfg(feature = "python")]
use pyo3::{intern, prelude::*, types::PyDict};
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

/// None invalidates the whole plan binding. A false proof with a valid binding
/// blocks only this employee and its descendants, preserving sibling receipts.
#[cfg(feature = "python")]
fn employee_wait_proof<'py>(
    node: &Bound<'py, PyAny>,
    step: &Bound<'py, PyAny>,
    output: &Bound<'py, PyAny>,
    published: &Bound<'py, PyAny>,
    envelopes: &Bound<'py, PyAny>,
) -> PyResult<Option<bool>> {
    use crate::{context::View, outcomes, verification::Report};
    use pyo3::types::PyTuple;
    let params = step.getattr("params")?;
    let expected = node.getattr("params")?;
    let worker = params.field("employee_id")?;
    let input = params.field("input")?;
    let skill = expected.field("input")?.field("management_skill_id")?;
    if !step.getattr("tool_id")?.eq(node.getattr("tool_id")?)?
        || !step.getattr("action")?.eq(node.getattr("action")?)?
        || !worker.eq(expected.field("employee_id")?)?
        || (!input.is_object() && input.truthy()?)
        || !input.field("management_skill_id")?.eq(skill)?
    {
        return Ok(None);
    }
    let outcome = output.object("business_outcome")?;
    if !step.getattr("status")?.equals("completed")?
        || !output.is_object()
        || !published.is_object()
        || !outcome.as_ref().unwrap_or(output).eq(published)?
    {
        return Ok(Some(false));
    }
    let tuple = output.py().get_type::<PyTuple>();
    for row in [output, published] {
        let owner = row.get("employee_id")?;
        if !owner.as_ref().unwrap_or(&worker).eq(&worker)? {
            return Ok(Some(false));
        }
        // Both scans consume their iterator. Traverse the envelope graph once.
        let rows = tuple.call1((envelopes.call1((row,))?,))?;
        if !outcomes::result_error(&rows)?.is_empty()
            || !outcomes::execution_outcome(&rows, true, true)?.1.is_empty()
        {
            return Ok(Some(false));
        }
        if row.is(published) {
            break;
        }
    }
    Ok(Some(true))
}

// Bind the entire frozen plan before projecting any original SQL output.
// A follow-up may supersede a call, never the identities of two distinct steps.
#[cfg(feature = "python")]
type Batch<'py> = (
    crate::verification::Row<'py>,
    crate::verification::Row<'py>,
    crate::verification::Row<'py>,
    bool,
    bool,
);

#[cfg(feature = "python")]
#[pyfunction]
fn employee_receipts<'py>(
    plan: &Bound<'py, PyAny>,
    run: &Bound<'py, PyAny>,
    envelopes: &Bound<'py, PyAny>,
    verify: Option<&Bound<'py, PyAny>>,
) -> PyResult<Option<Batch<'py>>> {
    use crate::{context::View, reverify::by_step, runtime_receipts::attr};
    let py = run.py();
    let steps = attr!(run, "steps");
    let Some(expected) = crate::plan::plan_bindings(&steps, &attr!(plan, "nodes"))? else {
        return Ok(None);
    };
    if !attr!(plan, "plan_id").eq(attr!(run, "plan_id"))?
        || by_step(&steps)?.len() != expected.len()
    {
        return Ok(None);
    }
    let status = attr!(run, "status");
    let waiting = verify.is_some() && status.eq("waiting_user")?;
    let latest = if verify.is_some() {
        by_step(&attr!(run, "tool_calls"))?
    } else {
        PyDict::new(py)
    };
    let outputs = if waiting {
        None
    } else {
        attr!(run, "final_output")
            .get("node_outputs")?
            .and_then(|x| x.cast_into::<PyDict>().ok())
    };
    if let Some(rows) = &outputs {
        for (id, _) in rows.iter() {
            if !expected.contains(id)? {
                return Ok(None);
            }
        }
    }
    let mut receipts = Vec::with_capacity(expected.len());
    let candidates = PyDict::new(py);
    for step in steps.try_iter()? {
        let step = step?;
        let id = attr!(step, "node_id");
        let node = expected.as_any().get_item(&id)?;
        let parents = attr!(step, "depends_on").extract::<Vec<String>>()?;
        if parents != attr!(node, "depends_on").extract::<Vec<String>>()? {
            return Ok(None);
        }
        let output = match verify {
            Some(check) => check.call1((run, &step, latest.get_item(attr!(step, "step_id"))?))?,
            None => attr!(step, "output"),
        };
        let published = match &outputs {
            _ if waiting => output.clone(),
            Some(rows) => rows
                .get_item(&id)?
                .unwrap_or_else(|| py.None().into_bound(py)),
            None => py.None().into_bound(py),
        };
        let Some(valid) = employee_wait_proof(&node, &step, &output, &published, envelopes)? else {
            return Ok(None);
        };
        if valid {
            candidates.set_item(&id, published)?;
        }
        receipts.push((
            id.extract()?,
            parents,
            attr!(step, "status").extract()?,
            valid,
        ));
    }
    let (accepted, success, ready) = employee_wait(receipts, status.extract()?);
    for key in candidates.keys().iter() {
        if !accepted.contains(key.extract::<&str>()?) {
            candidates.del_item(key)?;
        }
    }
    Ok(Some((expected, latest, candidates, success, ready)))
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

/// A pending child keeps its first published identities. As in Codex's
/// completion path, notification never dispatches the child again.
#[cfg(feature = "python")]
#[pyfunction(signature=(data, steps, *, cron=false))]
fn employee_pending_result<'py>(
    data: &Bound<'py, PyDict>,
    steps: &Bound<'py, pyo3::types::PyType>,
    cron: bool,
) -> PyResult<Bound<'py, PyDict>> {
    use pyo3::types::{PyBool, PyInt, PyString};
    let out = PyDict::new(data.py());
    let mut rows = crate::envelopes::python_rows(data, steps, false);
    // Keep the visited prefix. An early unknown verdict must still include
    // identity fields from later envelopes, without a second graph walk.
    let mut seen = Vec::new();
    let observed = rows.by_ref().inspect(|row| {
        if let Ok(row) = row {
            seen.push(row.clone());
        }
    });
    let state = crate::outcomes::Outcome::scan(observed, true, true)?
        .project()
        .1;
    let flag = match state {
        "" => return Ok(out),
        "unknown" => "reconciliation_required",
        "waiting_approval" => "pending_approval",
        "waiting_input" => "needs_user_input",
        "waiting_auth" => "requires_token",
        _ => "",
    };
    out.set_item("execution_state", state)?;
    let fields = if cron {
        "run_id agent_run_id task_id execution_id"
    } else {
        out.set_item("retryable", false)?;
        if !flag.is_empty() {
            out.set_item(flag, true)?;
        }
        "agent_run_id run_id task_id turn_id plan_id approval_request_id approval_request_ids"
    };
    for row in seen.into_iter().map(Ok).chain(rows) {
        let row = row?.cast_into::<PyDict>()?;
        for key in fields.split_ascii_whitespace() {
            let Some(value) = row.get_item(key)? else {
                continue;
            };
            if out.contains(key)? || !value.is_truthy()? {
                continue;
            }
            if cron {
                // The scheduler records distinct textual IDs, never aliases or booleans.
                if value.is_instance_of::<PyString>()
                    || (value.is_instance_of::<PyInt>() && !value.is_instance_of::<PyBool>())
                {
                    out.set_item(key, value.str()?)?;
                }
            } else if matches!(key, "agent_run_id" | "run_id") {
                let id = value.str()?;
                out.set_item("agent_run_id", &id)?;
                out.set_item("run_id", id)?;
            } else {
                out.set_item(key, value)?;
            }
        }
    }
    Ok(out)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(employee_pending_result, m)?)?;
    m.add_function(wrap_pyfunction!(employee_receipts, m)?)?;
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
