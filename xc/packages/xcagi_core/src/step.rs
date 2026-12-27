//! A tool result is separate from the permission to dispatch or replay it.
//! Only host-verified admissions can exempt an unfinished plan from recovery.
use crate::outcomes::{execution_outcome, finish_outcome, scan};
use crate::verification::{child, flag, text, Row};
use pyo3::{
    prelude::*,
    types::{PyDict, PyTuple},
};

type Value<'py> = Bound<'py, PyAny>;

fn accepts_wait(state: &str, delegated: bool, include_blocked: bool) -> bool {
    match state {
        "pending" | "accepted" | "queued" | "running" | "processing" => true,
        "waiting_user" | "waiting_approval" | "waiting_input" => delegated,
        "blocked" => include_blocked,
        _ => false,
    }
}

fn employee_wait(output: &Row<'_>) -> PyResult<bool> {
    let Some(data) = child(output, "data")? else {
        return Ok(false);
    };
    let scope = dict_field!(&data, "validation_scope");
    let assignment = text(&data, "assignment_protocol", "employee.assignments.v1")?;
    if assignment {
        scope.hash()?;
    }
    Ok((scope.eq("canonical_agent_run")?
        || assignment
            && (scope.eq("agent_run_execution_receipt")?
                || scope.eq("agent_run_admission_receipt")?))
        && dict_field!(&data, "agent_run_id")
            .str()?
            .to_string_lossy()
            .starts_with("run_")
        && flag(&data, "business_success", false)?)
}

/// Keep the host's canonical envelope walk, including its read-only verdict
/// exception. A child wait permits observation only, never proves completion.
#[pyfunction]
pub(crate) fn receipt_retention(
    output: &Row<'_>,
    include_blocked: bool,
    envelopes: &Value<'_>,
) -> PyResult<(bool, &'static str, bool, bool)> {
    let rows = output
        .py()
        .get_type::<PyTuple>()
        .call1((envelopes.call1((output,))?,))?;
    let mut delegated = false;
    let mut invalid = false;
    for item in rows.cast::<PyTuple>()? {
        let row = item.cast::<PyDict>()?;
        let native = text(row, "runtime", "xiaox")?
            && text(row, "handler", "agent")?
            && dict_field!(row, "run_id")
                .str()?
                .to_string_lossy()
                .starts_with("run_")
            && flag(row, "business_completed", false)?
            && matches!(
                execution_outcome(&envelopes.call1((row,))?, true, true)?.1,
                "waiting_approval" | "waiting_input"
            );
        delegated |= native;
        invalid |= !native && flag(row, "ok", false)?
            || dict_field!(row, "error_code").is_truthy()?
            || include_blocked && dict_field!(row, "error").is_truthy()?;
    }
    delegated |= employee_wait(output)?;
    let (facts, error) = scan(&rows, true, true)?;
    let (wait, state, unknown, reconcile) = finish_outcome(&facts, error)?;
    let accepted = !unknown
        && !invalid
        && !facts.rejected_receipt
        && accepts_wait(state, delegated, include_blocked);
    Ok((accepted, wait, reconcile, unknown))
}

#[pyfunction]
fn step_recovery(
    reconcile: bool,
    unknown: bool,
    verified: bool,
    output: &Row<'_>,
    tool: &str,
) -> PyResult<(bool, &'static str)> {
    let state = match (reconcile && !verified, unknown) {
        (true, true) => "manual_reconciliation_required",
        (true, false) => "result_pending",
        _ => "",
    };
    let stop = !state.is_empty()
        || flag(output, "retryable", false)?
            && (!flag(output, "success", true)? || tool == "catalog_products_v1");
    Ok((stop, state))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(receipt_retention, m)?)?;
    m.add_function(wrap_pyfunction!(step_recovery, m)?)
}
