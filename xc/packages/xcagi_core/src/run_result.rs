//! A completed Codex turn can still leave an XCAGI write or model bill unresolved.
use crate::{
    agent_turn::{ACTIVE, WAITING},
    context::View,
    outcomes::Receipt,
};
#[cfg(feature = "python")]
mod imports;
#[cfg(feature = "python")]
mod publication;
#[cfg(feature = "python")]
use crate::verification::Row;
#[cfg(feature = "python")]
pub(crate) use publication::{budget_message, runtime_budget_stop_reason};
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyDict, PyFrozenSet, PyList},
};
#[cfg(feature = "python")]
type Value<'py> = Bound<'py, PyAny>;

/// The latest pending request wins, with the envelope ahead of its data.
/// Facts overwrite in source order without exposing the entire tool response.
pub fn business_receipts<V: Receipt>(
    payloads: impl IntoIterator<Item = V>,
    mut emit: impl FnMut(&'static str, V) -> Result<(), V::Error>,
) -> Result<Option<V>, V::Error> {
    let mut pending = None;
    for row in payloads {
        let nested = row.field("data")?;
        if let Some(source) = if row.yes("pending_approval")? {
            Some(&row)
        } else {
            nested.yes("pending_approval")?.then_some(&nested)
        } {
            pending = Some(source.clone());
        }
        if let Some(summary) = row.get("numeric_summary")? {
            let sum = summary.field("total_amount")?.field("sum")?;
            if sum.numeric_scalar() {
                emit("amount_total", sum)?;
            }
        }
        for source in [row, nested] {
            if !source.is_object() {
                continue;
            }
            for key in [
                "id",
                "customer_id",
                "product_id",
                "material_id",
                "order_id",
                "record_id",
                "request_id",
                "request_no",
                "order_number",
                "document_id",
                "doc_name",
                "name",
                "created",
                "updated",
                "deleted",
                "deleted_documents",
                "deleted_chunks",
                "deleted_templates",
                "deleted_memories",
                "skipped_templates",
                "count",
                "total",
                "row_count",
            ] {
                if let Some(v) = source.get(key)? {
                    if v.numeric_scalar() || (v.is_string() && !v.equals("")?) {
                        emit(key, v)?;
                    }
                }
            }
        }
    }
    Ok(pending)
}

#[cfg(feature = "python")]
#[pyfunction]
fn business_result_receipts<'py>(
    payloads: &Bound<'py, PyList>,
) -> PyResult<(Row<'py>, Option<Value<'py>>)> {
    let facts = PyDict::new(payloads.py());
    let pending = business_receipts(payloads.iter(), |key, v| facts.set_item(key, v))?;
    Ok((facts, pending))
}

pub type CallPair<V> = Result<(V, V), <V as View>::Error>;

/// Preserve the original manifest's nonempty flag independently of the
/// paired iterator. Rows may be streamed and the verifier may stop early.
pub struct Calls<I> {
    pub nonempty: bool,
    pub pairs: I,
}

// Peers can verify a navigation read, but cannot settle another operation's
// write or permit release while the original model request is unsettled.
pub fn receipt_status<V: Receipt>(
    result: &V,
    calls: Calls<impl IntoIterator<Item = CallPair<V>>>,
    runtime: &str,
    unsettled: bool,
    mut verify: impl FnMut(&V) -> Result<bool, V::Error>,
    unknown_output: impl FnOnce() -> Result<bool, V::Error>,
    failed_reads: impl FnOnce() -> Result<bool, V::Error>,
) -> Result<&'static str, V::Error> {
    let (mut unknown, mut failed, mut waiting, mut active) = (false, false, false, false);
    let mut all_verified = unsettled && calls.nonempty;
    let mut unbound = false;
    for pair in calls.pairs {
        let (row, call) = pair?;
        let state = call.field("execution_state")?;
        let label = state.string().unwrap_or_default();
        unknown |= label == "unknown";
        failed |= label == "failed";
        waiting |= WAITING.contains(&label);
        active |= ACTIVE.contains(&label);
        let write = !unbound && call.yes("success")? && !row.yes("read_only")?;
        if write || all_verified {
            let verified = verify(&row)?;
            unbound |= write && !verified;
            all_verified &= verified;
        }
    }
    let error = result.field("error_code")?;
    if matches!(runtime, "failed" | "completed")
        && (!error.truthy()? || error.equals("business_read_failed")?)
        && (unknown || (runtime == "failed" && failed))
        && !unsettled
        && !unknown_output()?
        && !result.marked("pending_approval")?
        && failed_reads()?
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
pub fn goal_status<V: Receipt>(
    calls: Calls<impl IntoIterator<Item = CallPair<V>>>,
    runtime: &str,
    coverage: &V,
    publish: impl FnOnce(bool) -> Result<(), V::Error>,
    reviewed: impl FnOnce() -> Result<bool, V::Error>,
    mut no_effect: impl FnMut(V) -> Result<bool, V::Error>,
) -> Result<(&'static str, usize), V::Error> {
    let (mut verified, mut has_write, mut all_reads) = (0usize, false, calls.nonempty);
    let mut failures = vec![];
    let mut all_successes_verified = true;
    for pair in calls.pairs {
        let (row, call) = pair?;
        let read = row.yes("read_only")?;
        all_reads &= read;
        if call.marked("verified")? {
            verified += 1;
            has_write |= !read;
        } else {
            all_successes_verified &= !row.field("receipt")?.yes("success")?;
        }
        match call.field("execution_state")?.string() {
            Some("cancelled" | "rejected") => failures.push(None),
            Some("failed") if !read => failures.push(Some(row)),
            _ => {}
        }
    }
    publish(verified > 0 && all_successes_verified)?;
    let complete = coverage.marked("completed")?;
    if has_write {
        for failure in failures {
            if let Some(row) = failure {
                if complete && no_effect(row.field("receipt")?)? {
                    continue;
                }
            }
            return Ok(("partial", verified));
        }
    }
    let reply = coverage.field("mode")?.string() == Some("reply");
    let missing = coverage.field("error_code")?;
    let status = if runtime != "completed"
        && (!complete || reply || matches!(runtime, "cancelled" | "paused"))
    {
        "runtime_failure"
    } else if missing.equals("empty_reply")?
        || missing.equals("read_answer_mismatch")?
        || (complete && reply && !reviewed()?)
    {
        "reply_failure"
    } else if complete {
        "completed"
    } else if coverage.field("basis")?.string() != Some("receipts") {
        "goal_verification_required"
    } else if missing.equals("attachment_evidence_missing")? {
        "attachment_evidence_missing"
    } else if all_reads {
        "business_read_failed"
    } else {
        "execution_receipt_missing"
    };
    Ok((status, verified))
}

#[cfg(feature = "python")]
fn pair_calls<'py>(
    rows: &Value<'py>,
    calls: &Bound<'py, PyList>,
) -> PyResult<Calls<impl Iterator<Item = CallPair<Value<'py>>>>> {
    Ok(Calls {
        nonempty: !calls.is_empty(),
        pairs: rows.try_iter()?.zip(calls.iter()).map(|(row, call)| {
            Ok((
                row?.cast_into::<PyDict>()?.into_any(),
                call.cast_into::<PyDict>()?.into_any(),
            ))
        }),
    })
}
#[cfg(feature = "python")]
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
    receipt_status(
        result.as_any(),
        pair_calls(rows, &calls)?,
        runtime,
        unsettled,
        |row| verify.call1((row,))?.is_truthy(),
        || crate::runtime_receipts::unknown_output(result.as_any(), steps),
        || crate::runtime_receipts::reads::read_failure_batch(rows, verify, steps, false),
    )
}
#[cfg(feature = "python")]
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
    goal_status(
        pair_calls(rows, calls)?,
        runtime,
        coverage.as_any(),
        |verified| result.set_item("verified_operations", verified),
        || reviewed.call_method0("strip")?.is_truthy(),
        |receipt| no_effect.call1((receipt,))?.is_truthy(),
    )
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    imports::register(m)?;
    publication::register(m)?;
    m.add_function(wrap_pyfunction!(business_result_receipts, m)?)?;
    m.add("WAITING_STATES", PyFrozenSet::new(m.py(), WAITING)?)?;
    m.add("ACTIVE_STATES", PyFrozenSet::new(m.py(), ACTIVE)?)?;
    m.add_function(wrap_pyfunction!(runtime_receipt_status, m)?)?;
    m.add_function(wrap_pyfunction!(runtime_goal_status, m)?)
}

#[test]
fn terminal_turn_does_not_release_unsettled_writes() {
    use serde_json::json;
    let row = json!({"receipt":{"id":"original"}});
    let success = json!({"execution_state":"completed","success":true,"verified":true});
    let failed = json!({"execution_state":"failed"});
    let result = &json!({});
    let coverage = &json!({"completed":true});
    let batch = || Calls {
        nonempty: true,
        pairs: [Ok((&row, &success)), Ok((&row, &failed))],
    };
    let state = receipt_status(
        &result,
        batch(),
        "completed",
        true,
        |_| Ok(false),
        || panic!(),
        || panic!(),
    )
    .unwrap();
    assert_eq!(state, "unknown");
    for (proof, expected) in [(true, "completed"), (false, "partial")] {
        let status = goal_status(
            batch(),
            "completed",
            &coverage,
            |v| {
                assert!(v);
                Ok(())
            },
            || panic!(),
            |receipt| {
                assert_eq!(receipt["id"], "original");
                Ok(proof)
            },
        )
        .unwrap();
        assert_eq!(status, (expected, 1));
    }
}
