//! Codex wait completion signals activity. Only bound XCAGI receipts can
//! complete a handoff. Observing them never schedules or retries a child.
use crate::plan::PlanGraph;
#[cfg(feature = "python")]
use crate::verification::Row;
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
type Batch<'py> = (Row<'py>, Row<'py>, Row<'py>, bool, bool);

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

/// As in Codex multi_agents/wait.rs, project only observed targets back to
/// caller names. XCAGI can admit a waiting graph without certifying its work.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_collaboration_receipts<'py>(
    employee: &Bound<'py, PyAny>,
    plan: &Bound<'py, PyAny>,
    run: &Bound<'py, PyAny>,
    protocol: &str,
    envelopes: &Bound<'py, PyAny>,
    verify: &Bound<'py, PyAny>,
    child_state: &Bound<'py, PyAny>,
) -> PyResult<(Row<'py>, Row<'py>, Row<'py>)> {
    use crate::{context::View, memory_graph::object, runtime_receipts::attr};
    use pyo3::types::{PyList, PyString};
    let py = run.py();
    let meta = attr!(plan, "metadata");
    let assignment = meta.field("assignment_protocol")?.eq(protocol)?;
    let batch = employee_receipts(plan, run, envelopes, assignment.then_some(verify))?;
    let (expected, latest, outputs, success, ready) = match batch {
        Some(valid) => valid,
        None => {
            let expected = PyDict::new(py);
            for node in attr!(plan, "nodes").try_iter()? {
                let node = node?;
                expected.set_item(attr!(node, "node_id"), node)?;
            }
            (expected, PyDict::new(py), PyDict::new(py), false, false)
        }
    };
    let error = attr!(run, "error");
    let admission = assignment
        && ready
        && !error.is_truthy()?
        && child_state.call1((run,))?.eq("waiting_approval")?;
    let nodes = PyList::empty(py);
    for step in attr!(run, "steps").try_iter()? {
        let step = step?;
        let id = attr!(step, "node_id");
        nodes.append(object!(py; node_id:&id, task_id:&id,
            employee_id:attr!(step,"params").field("employee_id")?,
            step_id:attr!(step,"step_id"), status:attr!(step,"status"),
            success:outputs.contains(&id)?, tool_id:attr!(step,"tool_id"), error:attr!(step,"error")))?;
    }
    let completed = outputs.keys();
    let remaining = PyList::empty(py);
    for (id, _) in expected.iter() {
        if !outputs.contains(&id)? {
            remaining.append(id)?;
        }
    }
    completed.sort()?;
    remaining.sort()?;
    let status = attr!(run, "status");
    let message = if admission {
        PyString::new(py, "拆分任务已准入；仍须原审批与独立业务验收").into_any()
    } else if error.is_truthy()? {
        error
    } else if success {
        let text = attr!(run, "final_output").field("message")?;
        let value = if text.is_truthy()? { &text } else { &status };
        value.str()?.into_any()
    } else {
        PyString::new(py, "协作节点未全部完成或回执不一致，未放行下游").into_any()
    };
    let run_id = attr!(run, "run_id");
    let result = object!(py; skipped:false, employee_id:employee, plan_id:attr!(run,"plan_id"),
        agent_run_id:&run_id, task_id:attr!(run,metadata,"task_context").get("task_id")?.unwrap_or_else(||run_id.clone()),
        status:if !success && status.eq("completed")? { intern!(py,"incomplete").as_any() } else { &status },
        success:success || admission,
        validation_scope:if admission {"agent_run_admission_receipt"} else {"agent_run_execution_receipt"},
        independent_verified:false, message:message, node_outputs:&outputs, node_results:nodes,
        partial_completion:!outputs.is_empty() && !success, completed_node_ids:completed, remaining_node_ids:remaining);
    if assignment {
        let aliases = PyDict::new(py);
        let ids = meta.get_item("assignment_task_ids")?;
        for (name, id) in ids.cast::<PyDict>()?.iter() {
            if let Some(output) = outputs.get_item(id)? {
                aliases.set_item(name, output)?;
            }
        }
        result.set_item("assignment_protocol", protocol)?;
        result.set_item("business_success", success)?;
        result.set_item("assignment_outputs", aliases)?;
    }
    if admission {
        result.set_item("execution_state", "waiting_approval")?;
    } else if !success {
        result.set_item("error_code", "employee_collaboration_incomplete")?;
    }
    Ok((result, expected, latest))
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

// As in Codex agent/control/completion.rs, a parent notification cannot
// complete a separate turn. Only a bound single-step handoff may request
// independent readback. An ambiguous failure keeps the original claim open.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_handoff_outcome<'py>(
    child: &Bound<'py, PyAny>,
    linked: &Bound<'py, PyAny>,
    state: &str,
    envelopes: &Bound<'py, PyAny>,
) -> PyResult<&'static str> {
    use crate::{
        outcomes::{execution_outcome, result_error},
        runtime_receipts::attr,
        verification::flag,
    };
    let steps = attr!(child, "steps");
    if state == "unknown"
        || steps.len()? != 1
        || execution_outcome(&envelopes.call1((linked,))?, false, true)?.2
    {
        return Ok("unknown");
    }
    if crate::employee::employee_handoff_pending(state) {
        return Ok("pending");
    }
    let step = steps.get_item(0)?;
    let status = attr!(step, "status");
    let output = attr!(step, "output");
    let result = attr!(child, "final_output");
    match attr!(child, "status").extract::<&str>()? {
        "completed"
            if status.eq("completed")?
                && result_error(&envelopes.call1((&result,))?)?.is_empty()
                && result_error(&envelopes.call1((&output,))?)?.is_empty() =>
        {
            return Ok("verify");
        }
        "blocked" if status.eq("failed")? && flag(output.cast::<PyDict>()?, "success", false)? => {}
        "failed" | "cancelled" | "rejected" => {}
        _ => return Ok("unknown"),
    }
    for row in [result, output] {
        let (wait, _, _, reconcile) = execution_outcome(&envelopes.call1((row,))?, false, false)?;
        if !wait.is_empty() || reconcile {
            return Ok("unknown");
        }
    }
    Ok("failed")
}

// A compatible employee reply is not independent proof of a business effect.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_verify_result<'py>(
    data: &Row<'py>,
    steps: &Bound<'py, pyo3::types::PyType>,
    employee_id: &Bound<'py, PyAny>,
    require_non_empty: bool,
) -> PyResult<(bool, String)> {
    use crate::{context::View, envelopes::python_rows, outcomes::scan_error};
    let error = scan_error(python_rows(data, steps, false))?;
    if !error.is_empty() {
        return Ok((false, error));
    }
    let strip = intern!(data.py(), "strip");
    let inner = crate::verification::child(data, "result")?;
    for row in std::iter::once(data).chain(&inner) {
        if let Some(id) = row.get_item(intern!(data.py(), "employee_id"))? {
            if id
                .str()?
                .call_method0(strip)?
                .ne(employee_id.call_method0(strip)?)?
            {
                return Ok((false, "员工输出身份与执行员工不一致".into()));
            }
        }
    }
    let payload = inner.as_ref().unwrap_or(data).as_any();
    if require_non_empty && !payload.is_truthy()? {
        return Ok((false, "员工输出为空".into()));
    }
    let summary = payload.field("summary")?;
    let empty = !summary.is_truthy()? || !summary.str()?.call_method0(strip)?.is_truthy()?;
    if require_non_empty
        && empty
        && !payload.field("items")?.is_truthy()?
        && !payload.field("sheets")?.is_truthy()?
        && !payload.field("outputs")?.is_truthy()?
    {
        return Ok((false, "缺少 summary/items/sheets".into()));
    }
    Ok((true, "ok".into()))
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
native_functions!(pub(crate) register;
    employee_verify_result, employee_pending_result, employee_receipts, employee_collaboration_receipts,
    employee_wait_summary, employee_wait, employee_handoff_outcome,
);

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
