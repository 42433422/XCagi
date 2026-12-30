//! Codex FunctionCallOutputPayload separates transport success from content.
//! A verified desktop transition is evidence for a fresh observation only.
use super::Report;

const TOOL: &str = "desktop_automation";
const OBSERVE: &str = "computer_observe";

fn single<V: Report>(receipt: &V) -> Result<Option<(V, V)>, V::Error> {
    let rows = receipt.field("tool_calls")?;
    if !rows.is_list() || rows.size()? != 1 {
        return Ok(None);
    }
    let Some(call) = rows.zero()? else {
        return Ok(None);
    };
    Ok(call.object("output")?.map(|out| (call, out)))
}

pub fn stale<V: Report>(r: &V) -> Result<bool, V::Error> {
    if !r.no("reconciliation_required")? {
        return Ok(false);
    }
    let Some((row, out)) = single(r)? else {
        return Ok(false);
    };
    Ok(out.text("code", "stale_observation")?
        && row.text("tool_id", TOOL)?
        && row.text("action", OBSERVE)?
        && out.no("executed")?)
}

pub fn progress<V: Report>(r: &V) -> Result<Option<V>, V::Error> {
    if !r.text("status", "completed")?
        || !r.yes("execution_receipt_verified")?
        || !r.yes("contract_checked")?
        || !r.no("business_effect_verified")?
        || r.marked("reconciliation_required")?
    {
        return Ok(None);
    }
    let Some((row, out)) = single(r)? else {
        return Ok(None);
    };
    if !row.text("tool_id", TOOL)? || !row.text("status", "completed")? || !out.yes("success")? {
        return Ok(None);
    }
    if row.text("action", OBSERVE)? && out.marked("snapshot_id")? {
        return out.get("sha256");
    }
    let Some(proof) = out.object("verification")? else {
        return Ok(None);
    };
    if row.text("action", "computer_execute")?
        && out.yes("verified")?
        && out.yes("executed")?
        && proof.text("scope", "new_native_button")?
        && proof.yes("initially_absent")?
    {
        return proof.get("query_sha256");
    }
    Ok(None)
}

pub fn invalidates<V: Report>(call: &V, generation: &V) -> Result<bool, V::Error> {
    if !call.field("generation")?.same(generation)? || !call.text("tool_id", TOOL)? {
        return Ok(false);
    }
    let r = call.field("receipt")?;
    Ok(stale(&r)?
        || (call.text("action", "computer_execute")?
            && call.text("state", "completed")?
            && r.yes("execution_receipt_verified")?
            && !r.marked("reconciliation_required")?))
}

pub fn read_only<V: Report>(call: &V) -> Result<bool, V::Error> {
    Ok(call.text("tool_id", TOOL)?
        && matches!(
            call.field("action")?.string(),
            Some("computer_status" | OBSERVE)
        )
        && call.yes("read_only")?
        && (call.text("state", "completed")?
            || (call.text("state", "failed")? && stale(&call.field("receipt")?)?)))
}

/// Live capture and independent receipt readback compare the same three
/// channels. Never accept a truncated RGB sample by comparing a prefix.
pub fn pixel_checks<V: Report>(pixels: &V, values: &V) -> Result<Vec<bool>, V::Error> {
    let (Some(pixels), Some(values)) = (pixels.list(), values.list()) else {
        return Ok(vec![]);
    };
    if pixels.len() != values.len() || pixels.len() > 16 {
        return Ok(vec![]);
    }
    pixels
        .zip(values)
        .map(|(p, actual)| {
            let target = p.field("rgb")?;
            let (Some(rgb), Some(actual)) = (target.list(), actual.list()) else {
                return Ok(false);
            };
            if rgb.len() != 3 || actual.len() != 3 {
                return Ok(false);
            }
            let tolerance = match p.get("tolerance")? {
                None => 0,
                Some(t) => match t.bounded(32) {
                    Some(n) => n,
                    None => return Ok(false),
                },
            };
            for (a, b) in rgb.zip(actual) {
                let (Some(x), Some(y)) = (a.bounded(255), b.bounded(255)) else {
                    return Ok(false);
                };
                if x.abs_diff(y) > tolerance {
                    return Ok(false);
                }
            }
            Ok(true)
        })
        .collect()
}

pub fn unconfirmed_input<V: Report>(result: &V) -> Result<bool, V::Error> {
    Ok(result.marked("executed")?
        || result.marked("may_have_executed")?
        || result.marked("outcome_unknown")?
        || result.marked("steps_completed")?
        || result.text("status", "outcome_unknown")?)
}

#[cfg(feature = "python")]
pub(crate) mod host {
    use super::*;
    use crate::{
        context::{Meter, View},
        outcomes::Receipt,
        verification::Row,
    };
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString},
    };
    type Obj<'p> = Bound<'p, PyAny>;

    #[pyfunction]
    fn desktop_pixel_checks(pixels: &Obj<'_>, values: &Obj<'_>) -> PyResult<Vec<bool>> {
        pixel_checks(pixels, values)
    }

    #[pyfunction]
    fn normalize_computer_effect<'p>(result: &Obj<'p>) -> PyResult<Row<'p>> {
        let py = result.py();
        let row = py
            .get_type::<PyDict>()
            .call1((result,))?
            .cast_into::<PyDict>()?;
        let r = row.as_any();
        let success = r.yes("success")? && r.yes("verified")?;
        row.set_item("success", success)?;
        if success {
            row.call_method1("pop", ("retryable", py.None()))?;
        } else {
            row.set_item("retryable", false)?;
        }
        if r.marked("code")? && !r.marked("error_code")? {
            row.set_item("error_code", r.field("code")?)?;
        }
        if !success && unconfirmed_input(r)? {
            row.set_item("outcome", "unknown")?;
            row.set_item("reconciliation_required", true)?;
        }
        Ok(row)
    }

    #[pyfunction]
    fn desktop_readback_failure<'p>(
        result: &Row<'p>,
        step_count: &Obj<'p>,
    ) -> PyResult<Option<Row<'p>>> {
        let r = result.as_any();
        if r.text("status", "needs_verification")?
            && r.yes("executed")?
            && r.no("success")?
            && r.no("verified")?
        {
            let steps = r.field("steps_completed")?;
            if steps.integer() && steps.eq(step_count)? {
                return Ok(None);
            }
        }
        if !r.marked("success")? && !r.marked("verified")? {
            return Ok(Some(result.clone()));
        }
        let copy = result.copy()?;
        copy.set_item("status", "outcome_unknown")?;
        copy.set_item("success", false)?;
        copy.set_item("verified", false)?;
        copy.set_item("verification", PyDict::new(r.py()))?;
        copy.set_item("artifacts", PyList::empty(r.py()))?;
        Ok(Some(copy))
    }

    #[pyfunction]
    fn desktop_progress<'p>(receipt: &Obj<'p>) -> PyResult<Bound<'p, PyString>> {
        match progress(receipt)? {
            Some(v) if v.is_truthy()? => v.str(),
            _ => Ok(PyString::new(receipt.py(), "")),
        }
    }

    #[pyfunction]
    fn stale_desktop_read(receipt: &Obj<'_>) -> PyResult<bool> {
        stale(receipt)
    }

    #[pyfunction]
    fn reassessment_reason(result: &Obj<'_>) -> PyResult<&'static str> {
        if result.marked("reconciliation_required")? || result.text("status", "unknown")? {
            return Ok("original_effect_requires_reconciliation");
        }
        if result.no("success")?
            && !result.marked("pending_approval")?
            && !stale(result)?
            && desktop_progress(result)?.is_empty()?
        {
            let code = result.field("error_code")?;
            code.hash_check()?;
            if !matches!(
                code.string(),
                Some(
                    "complexity_assessment_required"
                        | "complexity_plan_required"
                        | "desktop_observation_required"
                )
            ) {
                return Ok("execution_environment_changed");
            }
        }
        Ok("")
    }

    // Keep max()'s first-on-tie ordering. An input requires an unbroken chain
    // of read-only observations. Refresh considers only changes in this generation.
    fn latest<'p>(calls: &Obj<'p>, refresh: Option<&Obj<'p>>) -> PyResult<Option<Obj<'p>>> {
        let mut last: Option<(Obj<'p>, Obj<'p>)> = None;
        for call in calls.try_iter()? {
            let call = call?;
            if let Some(generation) = refresh {
                if !invalidates(&call, generation)? {
                    continue;
                }
            } else if !read_only(&call)? {
                return Ok(None);
            }
            let at = call
                .get("created_at")?
                .unwrap_or_else(|| intern!(call.py(), "").clone().into_any());
            if matches!(&last, Some((_, time)) if !at.gt(time)?) {
                continue;
            }
            last = Some((call, at));
        }
        Ok(last.map(|(row, _)| row))
    }
    #[pyfunction]
    fn last_desktop_change<'p>(calls: &Obj<'p>, generation: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
        latest(calls, Some(generation))
    }
    #[pyfunction]
    fn desktop_snapshot_matches(
        calls: &Obj<'_>,
        generation: &Obj<'_>,
        snapshot: &Obj<'_>,
    ) -> PyResult<bool> {
        let Some(last) = latest(calls, None)? else {
            return Ok(false);
        };
        let r = last.field("receipt")?;
        if !last.text("action", OBSERVE)?
            || !last.field("params")?.yes("include_controls")?
            || !last.field("generation")?.eq(generation)?
            || !r.yes("execution_receipt_verified")?
            || (!r.yes("success")? && desktop_progress(&r)?.is_empty()?)
            || r.marked("reconciliation_required")?
        {
            return Ok(false);
        }
        if let Some(rows) = r.get("tool_calls")? {
            for row in rows.try_iter()? {
                if row?.field("output")?.field("snapshot_id")?.eq(snapshot)? {
                    return Ok(true);
                }
            }
        }
        Ok(false)
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        native_functions!(m;normalize_computer_effect, desktop_readback_failure, desktop_pixel_checks, desktop_progress,stale_desktop_read,reassessment_reason,last_desktop_change,desktop_snapshot_matches)
    }
}
