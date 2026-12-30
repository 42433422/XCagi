//! Codex FunctionCallOutputPayload separates transport success from content.
//! A verified desktop transition is evidence for a fresh observation only.
use super::Report;

const TOOL: &str = "desktop_automation";
const OBSERVE: &str = "computer_observe";

fn single<V: Report>(receipt: &V) -> Result<Option<(V, V)>, V::Error> {
    let rows = receipt.field("tool_calls")?;
    let Some(mut items) = rows.list().filter(|rows| rows.len() == 1) else {
        return Ok(None);
    };
    let Some(call) = items.next() else {
        return Ok(None);
    };
    if !call.text("tool_id", TOOL)? {
        return Ok(None);
    }
    Ok(call.object("output")?.map(|out| (call, out)))
}

pub fn stale<V: Report>(r: &V) -> Result<bool, V::Error> {
    if !r.no("reconciliation_required")? {
        return Ok(false);
    }
    let Some((row, out)) = single(r)? else {
        return Ok(false);
    };
    Ok(row.text("action", OBSERVE)?
        && out.text("code", "stale_observation")?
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
    if !row.text("status", "completed")? || !out.yes("success")? {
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

#[cfg(feature = "python")]
pub(crate) mod host {
    use super::*;
    use crate::{context::View, outcomes::Receipt};
    use pyo3::{intern, prelude::*, types::PyString};
    type Obj<'p> = Bound<'p, PyAny>;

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
        native_functions!(m;desktop_progress,stale_desktop_read,reassessment_reason,last_desktop_change,desktop_snapshot_matches)
    }
}
