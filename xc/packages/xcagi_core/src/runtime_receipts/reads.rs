//! A failed read can be shown to the user, but only a settled failure can
//! precede a later verified result in a goal review.
use super::*;

fn failure(state: &str) -> bool {
    matches!(
        state,
        "failed"
            | "timed_out"
            | "interrupted"
            | "unknown"
            | "not_started"
            | "not_executed"
            | "cancelled"
            | "rejected"
    )
}

#[pyfunction]
fn matching_read_failure(
    row: &Dict<'_>,
    receipt: &Dict<'_>,
    steps: &Value<'_>,
    strict: bool,
) -> PyResult<bool> {
    let state = dict_field!(row, "state");
    if !state.extract::<&str>().is_ok_and(failure) || !state.eq(dict_field!(receipt, "status"))? {
        return Ok(false);
    }
    // Legacy display messages may lack IDs. An explicit mismatch always wins.
    let mode = if strict {
        Binding::Failed
    } else {
        Binding::Display
    };
    if !bound_ids(row, receipt, mode)? {
        return Ok(false);
    }
    for item in envelopes(receipt.as_any(), steps, true)?.try_iter()? {
        let part = item?.cast_into::<PyDict>()?;
        if dict_field!(&part, "pending_approval").is_truthy()?
            || dict_field!(&part, "committed").is_truthy()?
            || dict_field!(&part, "verified").is_truthy()?
            || dict_field!(&part, "reconciliation_required").is_truthy()?
            || dict_field!(&part, "requires_reconciliation").is_truthy()?
            || flag(&part, "success", true)?
            || flag(&part, "ok", true)?
        {
            return Ok(false);
        }
        let mut conflict = false;
        crate::outcomes::visit(&part, false, None, |s| conflict |= !failure(s))?;
        if conflict {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
pub(crate) fn read_failure_batch(
    rows: &Value<'_>,
    verify: &Value<'_>,
    steps: &Value<'_>,
    recovery: bool,
) -> PyResult<bool> {
    // Successful batches are the common case. Skip expensive verification
    // unless a failed attempt exists and the last call could prove progress.
    if recovery {
        let py = rows.py();
        if rows.len()? < 2 {
            return Ok(false);
        }
        let item = rows.get_item(-1)?;
        let Ok(last) = item.cast::<PyDict>() else {
            return Ok(false);
        };
        if !dict_field!(last, "state").eq(intern!(py, "completed"))? {
            return Ok(false);
        }
        let failed_state = intern!(py, "failed");
        let mut candidate = false;
        for row in rows.try_iter()? {
            let item = row?;
            let Ok(row) = item.cast::<PyDict>() else {
                return Ok(false);
            };
            if dict_field!(row, "state").eq(failed_state)? {
                candidate = true;
                break;
            }
        }
        if !candidate {
            return Ok(false);
        }
    }
    let mut failed = false;
    for item in rows.try_iter()? {
        let item = item?;
        let Ok(row) = item.cast::<PyDict>() else {
            return Ok(false);
        };
        let read = flag(row, "read_only", true)?;
        if !read && !recovery {
            return Ok(false);
        }
        if text(row, "state", "completed")? && verify.call1((row,))?.is_truthy()? {
            continue;
        }
        let settled = text(row, "state", "failed")?;
        if !read || (recovery && !settled) {
            return Ok(false);
        }
        let Some(receipt) = child(row, "receipt")? else {
            return Ok(false);
        };
        if !flag(&receipt, "success", false)?
            || dict_field!(&receipt, "needs_user_input").is_truthy()?
            || !matching_read_failure(row, &receipt, steps, true)?
        {
            return Ok(false);
        }
        let report = dict_field!(&receipt, "verification");
        if !report.is_none() {
            let Ok(review) = report.cast::<PyDict>() else {
                return Ok(false);
            };
            if dict_field!(review, "accepted").is_truthy()?
                || (text(row, "state", "unknown")? && flag(review, "accepted", false)?)
                || verification_supports_business_completion(&report)?
            {
                return Ok(false);
            }
        }
        // Ignore only the outer phase. Uncertain nested effects still block publication.
        let output = if settled {
            receipt
        } else {
            let copy = receipt.copy()?;
            copy.del_item("status")?;
            copy
        };
        if unknown_output(output.as_any(), steps)? {
            return Ok(false);
        }
        failed = true;
    }
    Ok(failed)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(matching_read_failure, m)?)?;
    m.add_function(wrap_pyfunction!(read_failure_batch, m)?)
}
