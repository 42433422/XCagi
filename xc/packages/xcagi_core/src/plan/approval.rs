//! Codex state/turn.rs consumes a pending approval only for the original turn.
//! XCAGI matches the durable graph and tenant before the host's atomic update.
use crate::context::View;
use pyo3::{exceptions::PyValueError, prelude::*};
type Value<'py> = Bound<'py, PyAny>;

fn import_step<'py>(
    snapshot: &Value<'py>,
    checkpoint: &Value<'py>,
) -> PyResult<Option<Value<'py>>> {
    let nodes = snapshot.field("plan")?.getattr("nodes")?;
    if nodes.len()? != 1 {
        return Ok(None);
    }
    let node = nodes.get_item(0)?;
    let params = checkpoint.field("elt_params")?;
    Ok((params.is_object()
        && node.getattr("tool_id")?.eq("elt_import")?
        && node.getattr("action")?.eq("execute")?
        && node.getattr("params")?.eq(params)?)
    .then_some(node))
}

#[pyfunction]
fn approval_claim_matches(
    snapshot: &Value<'_>,
    run_id: &str,
    step_id: &str,
    row: &Value<'_>,
    authorized: bool,
    checkpoint: &Value<'_>,
) -> PyResult<bool> {
    if checkpoint.is_none() {
        return Ok(snapshot.field("agent_run_id")?.eq(run_id)?
            && snapshot.field("approved_step_id")?.eq(step_id)?);
    }
    let context = snapshot.field("runtime_context")?;
    if !authorized
        || !context.field("cross_module_http")?.is_true()
        || context.field("cross_module_checkpoint")?.ne(checkpoint)?
        || checkpoint.field("run_id")?.ne(run_id)?
        || row
            .getattr("applicant_id")?
            .str()?
            .as_any()
            .ne(checkpoint.field("user_id")?)?
        || row
            .getattr("tenant_id")?
            .str()?
            .as_any()
            .ne(checkpoint.field("tenant_id")?)?
    {
        return Ok(false);
    }
    match import_step(snapshot, checkpoint)? {
        Some(node) => node.getattr("node_id")?.eq(step_id),
        None => Ok(false),
    }
}

#[pyfunction]
fn approved_products<'py>(
    snapshot: &Value<'py>,
    run: &Value<'py>,
    checkpoint: &Value<'py>,
    request_id: &str,
    tenant: &str,
    fingerprint: &Value<'py>,
) -> PyResult<Value<'py>> {
    let mismatch = || PyValueError::new_err("审批与任务身份不一致，已阻止写入");
    let context = snapshot.field("runtime_context")?;
    let metadata = run.getattr("metadata")?;
    let stored = metadata.field("runtime_context")?;
    let products = checkpoint.field("qualifying")?;
    if !products.every(|v| Ok(v.is_object()))?
        || stored.field("cross_module_checkpoint")?.ne(checkpoint)?
        || context.field("cross_module_checkpoint")?.ne(checkpoint)?
        || run
            .getattr("user_id")?
            .str()?
            .as_any()
            .ne(checkpoint.field("user_id")?.str()?)?
        || run.getattr("run_id")?.ne(checkpoint.field("run_id")?)?
        || metadata.field("approval_request_id")?.ne(request_id)?
        || checkpoint.field("tenant_id")?.ne(tenant)?
    {
        return Err(mismatch());
    }
    for key in ["tenant_id", "user_id", "task_id"] {
        let id = checkpoint.field(key)?;
        if !id.is_truthy()?
            || context.field(key)?.str()?.as_any().ne(id.str()?)?
            || stored.field(key)?.str()?.as_any().ne(id.str()?)?
        {
            return Err(mismatch());
        }
    }
    if import_step(snapshot, checkpoint)?.is_none()
        || checkpoint
            .field("approval_fingerprint")?
            .ne(fingerprint.call1((checkpoint, checkpoint.field("elt_params")?))?)?
    {
        return Err(PyValueError::new_err(
            "审批参数与上传快照不一致，已阻止写入",
        ));
    }
    Ok(products)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(approval_claim_matches, m)?)?;
    m.add_function(wrap_pyfunction!(approved_products, m)?)
}
