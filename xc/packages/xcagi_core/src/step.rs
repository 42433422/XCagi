//! Codex FunctionCallOutputPayload.success is metadata, not proof of execution.
//! Only host-verified admissions can exempt an unfinished plan from recovery.
#[cfg(feature = "python")]
mod execution;
use crate::outcomes::{Outcome, Receipt};
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyDict, PyType},
};
use serde_json::Value;

pub type Retention = (bool, &'static str, bool, bool);

fn employee_wait<R: Receipt>(output: &R) -> Result<bool, R::Error> {
    let Some(data) = output.get("data")?.filter(crate::context::View::is_object) else {
        return Ok(false);
    };
    let scope = data.field("validation_scope")?;
    let assignment = data.field("assignment_protocol")?.string() == Some("employee.assignments.v1");
    if assignment {
        scope.hash_check()?;
    }
    Ok((scope.equals("canonical_agent_run")?
        || assignment
            && (scope.equals("agent_run_execution_receipt")?
                || scope.equals("agent_run_admission_receipt")?))
        && data.field("agent_run_id")?.run_id()?
        && data.no("business_success")?)
}

/// A child wait permits observation only. Errors are inspected across the
/// entire snapshot, even when the status scan may stop at an unknown outcome.
fn retain<R: Receipt, I: Iterator<Item = Result<R, R::Error>>>(
    output: &R,
    include_blocked: bool,
    rows: impl Fn() -> I,
    pending: impl Fn(&R) -> Result<&'static str, R::Error>,
) -> Result<Retention, R::Error> {
    let (mut delegated, mut invalid) = (false, false);
    for item in rows() {
        let row = item?;
        let native = row.field("runtime")?.string() == Some("xiaox")
            && row.field("handler")?.string() == Some("agent")
            && row.field("run_id")?.run_id()?
            && row.no("business_completed")?
            && matches!(pending(&row)?, "waiting_approval" | "waiting_input");
        delegated |= native;
        invalid |= !native && row.no("ok")?
            || row.marked("error_code")?
            || include_blocked && row.marked("error")?;
    }
    delegated |= employee_wait(output)?;
    let facts = Outcome::scan(rows(), true, true)?;
    let (wait, state, unknown, reconcile) = facts.project();
    let accepted = !unknown
        && !invalid
        && !facts.rejected_receipt
        && match state {
            "pending" | "accepted" | "queued" | "running" | "processing" => true,
            "waiting_user" | "waiting_approval" | "waiting_input" => delegated,
            "blocked" => include_blocked,
            _ => false,
        };
    Ok((accepted, wait, reconcile, unknown))
}

/// Admission, wait reason, reconciliation required, outcome unknown.
pub fn retention(output: &Value, include_blocked: bool) -> Retention {
    let rows = crate::envelopes::records(output, false);
    retain(
        &output,
        include_blocked,
        || rows.iter().map(|r| Ok(r.as_ref())),
        |row| Ok(crate::outcomes::execution_facts(row, false).1),
    )
    .unwrap()
}

fn recover<R: Receipt>(
    reconcile: bool,
    unknown: bool,
    verified: bool,
    output: &R,
    tool: &str,
) -> Result<(bool, &'static str), R::Error> {
    let state = match (reconcile && !verified, unknown) {
        (true, true) => "manual_reconciliation_required",
        (true, false) => "result_pending",
        _ => "",
    };
    let stop = !state.is_empty()
        || output.no("retryable")? && (!output.yes("success")? || tool == "catalog_products_v1");
    Ok((stop, state))
}

pub fn recovery(
    reconcile: bool,
    unknown: bool,
    verified: bool,
    output: &Value,
    tool: &str,
) -> (bool, &'static str) {
    recover(reconcile, unknown, verified, &output, tool).unwrap()
}

#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn receipt_retention<'p>(
    output: &Bound<'p, PyDict>,
    include_blocked: bool,
    steps: &Bound<'p, PyType>,
) -> PyResult<Retention> {
    use crate::envelopes::python_rows;
    // Reuse the host-aware walk for both passes. Never round-trip a row
    // through a Python generator to decide whether it is safe to continue.
    let rows = python_rows(output, steps, false).collect::<PyResult<Vec<_>>>()?;
    retain(
        output.as_any(),
        include_blocked,
        || rows.iter().cloned().map(Ok),
        |row| {
            Ok(
                Outcome::scan(python_rows(row.cast()?, steps, false), true, true)?
                    .project()
                    .1,
            )
        },
    )
}

#[cfg(feature = "python")]
#[pyfunction]
fn step_recovery(
    reconcile: bool,
    unknown: bool,
    verified: bool,
    output: &Bound<'_, PyDict>,
    tool: &str,
) -> PyResult<(bool, &'static str)> {
    recover(reconcile, unknown, verified, output.as_any(), tool)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    execution::register(m)?;
    m.add_function(wrap_pyfunction!(receipt_retention, m)?)?;
    m.add_function(wrap_pyfunction!(step_recovery, m)?)
}

#[test]
fn delegated_approval_cannot_hide_rejection_or_unsettled_effects() {
    use serde_json::json;
    let mut output = json!({
        "runtime":"xiaox", "handler":"agent", "run_id":"run_child",
        "business_completed":false, "ok":false, "status":"waiting_approval",
        "data":{"status":"failed"}
    });
    assert_eq!(retention(&output, false), (true, "approval", false, false));
    output["output"] = json!({"status":"denied"});
    assert!(!retention(&output, false).0);
    output["output"] = json!({"outcome":"unknown"});
    let (keep, wait, check, unknown) = retention(&output, false);
    assert_eq!(
        (keep, wait, check, unknown),
        (false, "approval", true, true)
    );
    assert_eq!(
        recovery(check, unknown, false, &output, "agent"),
        (true, "manual_reconciliation_required")
    );
}
