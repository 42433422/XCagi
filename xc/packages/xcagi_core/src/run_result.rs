//! A completed Codex turn can still leave an XCAGI write or model bill unresolved.
use crate::verification::{child, flag, text, Row};
use pyo3::{
    prelude::*,
    types::{PyDict, PyFrozenSet, PyList},
};

mod publication;

const WAITING: &[&str] = &[
    "waiting_user",
    "waiting_approval",
    "pending_approval",
    "waiting_auth",
];
const ACTIVE: &[&str] = &[
    "queued",
    "planning",
    "running",
    "retrying",
    "submitted",
    "accepted",
];
type Value<'py> = Bound<'py, PyAny>;

// Peers can verify a navigation read, but cannot settle another operation's
// write or permit release while the original model request is unsettled.
#[pyfunction]
fn runtime_receipt_status(
    result: &Row<'_>,
    rows: &Value<'_>,
    runtime: &str,
    unsettled: bool,
    verify: &Value<'_>,
    steps: &Value<'_>,
) -> PyResult<&'static str> {
    let calls = dict_field!(result, "tool_calls").cast_into::<PyList>()?;
    let (mut unknown, mut failed, mut waiting, mut active) = (false, false, false, false);
    let mut all_verified = unsettled && !calls.is_empty();
    let mut unbound = false;
    for (row, call) in rows.try_iter()?.zip(calls.iter()) {
        let row = row?.cast_into::<PyDict>()?;
        let call = call.cast::<PyDict>()?;
        let state = dict_field!(call, "execution_state");
        let label = state.extract::<&str>().unwrap_or_default();
        unknown |= label == "unknown";
        failed |= label == "failed";
        waiting |= WAITING.contains(&label);
        active |= ACTIVE.contains(&label);
        let write = !unbound && flag(call, "success", true)? && !flag(&row, "read_only", true)?;
        if write || all_verified {
            let verified = verify.call1((&row,))?.is_truthy()?;
            unbound |= write && !verified;
            all_verified &= verified;
        }
    }
    let error = dict_field!(result, "error_code");
    if matches!(runtime, "failed" | "completed")
        && (!error.is_truthy()? || error.eq("business_read_failed")?)
        && (unknown || (runtime == "failed" && failed))
        && !unsettled
        && !crate::runtime_receipts::unknown_output(result.as_any(), steps)?
        && !dict_field!(result, "pending_approval").is_truthy()?
        && crate::runtime_receipts::reads::read_failure_batch(rows, verify, steps, false)?
    {
        return Ok("business_read_failed");
    }
    Ok(if all_verified {
        "partial"
    } else if unknown || unbound || unsettled {
        "unknown"
    } else if waiting {
        "waiting_user"
    } else if active {
        "running"
    } else {
        ""
    })
}

// A historical failure stops blocking only with its own no-effect proof
// AND independent coverage of the full original goal.
#[pyfunction]
fn runtime_goal_status(
    result: &Row<'_>,
    rows: &Value<'_>,
    calls: &Bound<'_, PyList>,
    runtime: &str,
    coverage: &Row<'_>,
    reviewed: &Value<'_>,
    no_effect: &Value<'_>,
) -> PyResult<(&'static str, usize)> {
    let (mut verified, mut has_write, mut all_reads) = (0usize, false, !calls.is_empty());
    let mut failures = vec![];
    let mut all_successes_verified = true;
    for (row, call) in rows.try_iter()?.zip(calls.iter()) {
        let row = row?.cast_into::<PyDict>()?;
        let call = call.cast::<PyDict>()?;
        let read = flag(&row, "read_only", true)?;
        all_reads &= read;
        if dict_field!(call, "verified").is_truthy()? {
            verified += 1;
            has_write |= !read;
        } else if let Some(receipt) = child(&row, "receipt")? {
            all_successes_verified &= !flag(&receipt, "success", true)?;
        }
        match dict_field!(call, "execution_state").extract::<&str>() {
            Ok("cancelled" | "rejected") => failures.push(None),
            Ok("failed") if !read => failures.push(Some(row)),
            _ => {}
        }
    }
    result.set_item(
        "verified_operations",
        verified > 0 && all_successes_verified,
    )?;
    let complete = dict_field!(coverage, "completed").is_truthy()?;
    if has_write {
        for failure in failures {
            if let Some(row) = failure {
                if complete
                    && no_effect
                        .call1((dict_field!(&row, "receipt"),))?
                        .is_truthy()?
                {
                    continue;
                }
            }
            return Ok(("partial", verified));
        }
    }
    let reply = text(coverage, "mode", "reply")?;
    let missing = dict_field!(coverage, "error_code");
    let status = if runtime != "completed"
        && (!complete || reply || matches!(runtime, "cancelled" | "paused"))
    {
        "runtime_failure"
    } else if missing.eq("empty_reply")?
        || missing.eq("read_answer_mismatch")?
        || (complete && reply && !reviewed.call_method0("strip")?.is_truthy()?)
    {
        "reply_failure"
    } else if complete {
        "completed"
    } else if !text(coverage, "basis", "receipts")? {
        "goal_verification_required"
    } else if missing.eq("attachment_evidence_missing")? {
        "attachment_evidence_missing"
    } else if all_reads {
        "business_read_failed"
    } else {
        "execution_receipt_missing"
    };
    Ok((status, verified))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    publication::register(m)?;
    m.add("WAITING_STATES", PyFrozenSet::new(m.py(), WAITING)?)?;
    m.add("ACTIVE_STATES", PyFrozenSet::new(m.py(), ACTIVE)?)?;
    m.add_function(wrap_pyfunction!(runtime_receipt_status, m)?)?;
    m.add_function(wrap_pyfunction!(runtime_goal_status, m)?)
}
