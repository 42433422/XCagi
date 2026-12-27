//! As with Codex's execution guard, releasing a worker is separate from
//! completing the task. A queue write stays local until its owner wins CAS.
use crate::{
    memory_graph::object,
    queue::queue_settle,
    task::{task_state, TERMINAL},
    verification::Row,
};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList},
};

type Value<'py> = Bound<'py, PyAny>;

#[pyfunction]
#[pyo3(signature = (state, code, now, parked=true))]
fn queue_release<'py>(
    state: &str,
    code: &str,
    now: &Value<'py>,
    parked: bool,
) -> PyResult<Row<'py>> {
    let py = now.py();
    // Character count matches the DB column and Python slicing, not UTF-8 bytes.
    let end = code.char_indices().nth(64).map_or(code.len(), |(i, _)| i);
    let fields = object!(py; state:state, lease_owner:py.None(), lease_expires_at:py.None(),
        heartbeat_at:py.None(), last_error_code:(!code.is_empty()).then_some(&code[..end]), updated_at:now);
    if parked {
        fields.set_item(
            intern!(py, "finished_at"),
            TERMINAL.contains(&state).then_some(now),
        )?;
    }
    Ok(fields)
}

#[pyfunction]
fn queue_change<'py>(
    body: &Row<'py>,
    request: (&str, &str, bool),
    now: &Value<'py>,
    approval: (Value<'py>, bool),
    retry_at: &Value<'py>,
) -> PyResult<(Row<'py>, String)> {
    let py = now.py();
    let (token, code, budget) = request;
    let target = task_state("execution", token).unwrap_or(token);
    let (state, code) = queue_settle(
        target,
        code,
        budget,
        dict_field!(body, "effects").is_truthy()?,
    );
    let fields = queue_release(state, code, now, TERMINAL.contains(&state))?;
    if state == "queued" && !retry_at.is_none() {
        let at = retry_at.call0()?;
        fields.set_item(intern!(py, "available_at"), &at)?;
        body.set_item(intern!(py, "available_at"), at)?;
        fields.set_item(intern!(py, "finished_at"), py.None())?;
    }
    if code != crate::queue::VERIFY.1 {
        body.set_item(intern!(py, "effects"), PyList::empty(py))?;
    }
    if state == "waiting_approval" {
        let (approver, preserve) = approval;
        body.set_item(intern!(py, "approver"), approver)?;
        let stamp = intern!(py, "approval_requested_at");
        if !preserve || !body.contains(stamp)? {
            body.set_item(stamp, now)?;
        }
    }
    Ok((fields, code.to_owned()))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(queue_release, m)?)?;
    m.add_function(wrap_pyfunction!(queue_change, m)?)
}
