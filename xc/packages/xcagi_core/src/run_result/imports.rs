//! A terminal turn (Codex agent/status.rs) is distinct from a verified import.
//! Re-read the scoped receipt before publishing a result, even after a commit.
use super::{Receipt, Value, View};
use crate::context::Meter;
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::HashSet;

#[pyfunction]
fn import_delivery_ids(
    receipt: &Value<'_>,
    binding: &Value<'_>,
    fingerprint: &str,
    count: usize,
) -> PyResult<Vec<i64>> {
    let invalid = || PyValueError::new_err("导入回执与审批内容不一致");
    let written = receipt.field("written")?;
    let rows = written.list().ok_or_else(invalid)?;
    if rows.len() != count
        || receipt.field("binding")?.ne(binding)?
        || receipt.field("fingerprint")?.ne(fingerprint)?
    {
        return Err(invalid());
    }
    let mut seen = HashSet::with_capacity(count);
    rows.map(|row| {
        let raw = row.field("match_ref")?;
        let id = if raw.integer() {
            raw.extract().ok()
        } else {
            raw.string().and_then(|s| s.parse().ok())
        }
        .ok_or_else(invalid)?;
        if !seen.insert(id) {
            return Err(PyValueError::new_err("导入回执含重复产品"));
        }
        Ok(id)
    })
    .collect()
}

#[pyfunction]
fn import_checkpoint<'py>(run: &Value<'py>) -> PyResult<Option<(Value<'py>, Value<'py>)>> {
    let meta = run.getattr("metadata")?;
    let ctx = meta.field("runtime_context")?;
    if run.getattr("status")?.ne("completed")?
        || meta.field("cross_module_dispatch")?.ne("approved")?
        || !ctx.yes("cross_module_http")?
    {
        return Ok(None);
    }
    let checkpoint = ctx.field("cross_module_checkpoint")?;
    let request = meta.field("approval_request_id")?;
    let steps = run.getattr("steps")?;
    if !checkpoint.is_object() || !request.nonblank()? || steps.len()? != 1 {
        return Ok(None);
    }
    let step = steps.get_item(0)?;
    Ok((step.getattr("tool_id")?.eq("elt_import")?
        && step.getattr("action")?.eq("execute")?
        && step
            .getattr("params")?
            .eq(checkpoint.field("elt_params")?)?)
    .then_some((checkpoint, request)))
}

#[pyfunction]
fn import_outcome(
    verification: &Value<'_>,
    employee_ok: bool,
    source_unchanged: bool,
    download_sha: &str,
    expected_sha: &str,
) -> PyResult<(bool, &'static str, &'static str, bool)> {
    if verification.yes("accepted")?
        && employee_ok
        && source_unchanged
        && !expected_sha.is_empty()
        && download_sha == expected_sha
    {
        match verification.field("status")?.string() {
            Some("completed") => return Ok((true, "completed", "completed", true)),
            Some("partial") => return Ok((true, "partial", "completed", false)),
            _ => (),
        }
    }
    Ok((false, "failed", "failed", false))
}

#[pyfunction]
fn settled_import_status(
    run: &Value<'_>,
    checkpoint: &Value<'_>,
    stored: &Value<'_>,
    reference: &Value<'_>,
    count: usize,
) -> PyResult<Option<&'static str>> {
    let body = stored.field("body")?;
    let workflow = body.field("workflow")?;
    let data = body.field("data")?;
    let output = run.getattr("final_output")?;
    let result = output.field("business_result")?;
    let sha = checkpoint.field("result_sha256")?;
    let Some(expected) = sha.string().filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    let observed = result.field("sha256")?;
    let Some(anomalies) = checkpoint
        .field("anomaly_count")?
        .bounded(i64::MAX as usize)
    else {
        return Ok(None);
    };
    let Some(written) = data.field("stored_count")?.bounded(count) else {
        return Ok(None);
    };
    let (accepted, phase, _) = crate::plan::product_import_verdict(
        count as i64,
        anomalies as i64,
        written as i64,
        true,
        expected,
        observed.string(),
    );
    if !accepted
        || !body.yes("success")?
        || stored.field("http_status")?.bounded(200) != Some(200)
        || !workflow.yes("success")?
        || !workflow.yes("workflow_executed")?
        || workflow.field("verification_status")?.ne(phase)?
        || workflow.field("result_sha256")?.ne(&sha)?
        || workflow.field("stored_count")?.bounded(count) != Some(count)
        || workflow
            .field("approval_request_id")?
            .ne(run.getattr("metadata")?.field("approval_request_id")?)?
        || result.field("status")?.ne(phase)?
        || !result
            .field("success")?
            .is(pyo3::types::PyBool::new(run.py(), phase == "completed"))
        || data.field("status")?.ne(run.getattr("status")?)?
        || data.field("run_id")?.ne(run.getattr("run_id")?)?
        || data.field("task_id")?.ne(checkpoint.field("task_id")?)?
        || data.field("final_output")?.ne(output)?
    {
        return Ok(None);
    }
    for row in [&workflow, &result] {
        if !row.yes("employee_success")?
            || !row.yes("source_unchanged")?
            || !row.yes("loaded_from_storage")?
        {
            return Ok(None);
        }
    }
    for row in [stored, &body] {
        if row.field("execution_status")?.ne(phase)?
            || row.field("business_result_ref")?.ne(reference)?
            || row
                .field("idempotency_key")?
                .ne(checkpoint.field("idempotency_key")?)?
            || row
                .field("request_digest")?
                .ne(checkpoint.field("approval_fingerprint")?)?
        {
            return Ok(None);
        }
    }
    Ok(Some(phase))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(import_checkpoint, m)?)?;
    m.add_function(wrap_pyfunction!(import_delivery_ids, m)?)?;
    m.add_function(wrap_pyfunction!(import_outcome, m)?)?;
    m.add_function(wrap_pyfunction!(settled_import_status, m)?)
}
