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

// Check the stored values before the workflow loader can coerce a tool or action
// to text. Like Codex with_cached_approval, the entire key must still match.
#[pyfunction]
fn authorized_step_matches_plan<'p>(run: &Value<'p>, step: &Value<'p>) -> PyResult<bool> {
    use pyo3::types::{PyDict, PyList};
    let nodes = run.getattr("metadata")?.field("plan")?.field("nodes")?;
    let Some(rows) = nodes.list().filter(|rows| rows.len() != 0) else {
        return Ok(true);
    };
    let id = step.getattr("node_id")?;
    for node in rows {
        if !node.is_object() || node.field("node_id")?.ne(&id)? {
            continue;
        }
        let py = run.py();
        for key in ["tool_id", "action", "params", "depends_on"] {
            let value = node.field(key)?;
            let expected = match key {
                "params" if !value.is_truthy()? => PyDict::new(py).into_any(),
                "depends_on" if !value.is_truthy()? => PyList::empty(py).into_any(),
                "params" if !value.is_object() => py.get_type::<PyDict>().call1((value,))?,
                "depends_on" if !value.is_list() => py.get_type::<PyList>().call1((value,))?,
                _ => value,
            };
            if expected.ne(step.getattr(key)?)? {
                return Ok(false);
            }
        }
        return Ok(true);
    }
    Ok(false)
}

// A terminal projection must match one original call. The host still checks
// ownership, the source binding, and the independent business readback.
#[pyfunction]
fn catalog_terminal_matches<'p>(run: &Value<'p>, step: &Value<'p>) -> PyResult<bool> {
    use pyo3::types::{PyDict, PyInt};
    let steps = run.getattr("steps")?;
    let action = step.getattr("action")?;
    let params = step.getattr("params")?;
    let output = step.getattr("output")?;
    let meta = run.getattr("metadata")?;
    let recovery = meta.field("recovery")?;
    let calls = run.getattr("tool_calls")?;
    if steps.len()? != 1
        || !steps.get_item(0)?.is(step)
        || calls.len()? != 1
        || step.getattr("tool_id")?.ne("catalog_products_v1")?
        || !matches!(action.string(), Some("append_price" | "correct_price"))
        || params.field("action")?.ne(&action)?
        || !meta.field("catalog_price_binding")?.is_object()
        || !meta.field("runtime_context")?.is_object()
        || !(recovery.is_null() || recovery.is_object())
        || recovery
            .field("state")?
            .eq("manual_reconciliation_required")?
        || !output.is_object()
        || !crate::execution::catalog_receipt_matches(output.cast::<PyDict>()?)?
    {
        return Ok(false);
    }
    let verification = output.field("business_verification")?;
    let data = output.field("data")?;
    let id = data.field("id")?;
    let operation = data.field("operation_id")?;
    let status = if output.field("success")?.is_true() {
        "completed"
    } else {
        "failed"
    };
    let key = format!(
        "agent:{}:{}",
        run.getattr("run_id")?,
        step.getattr("step_id")?
    );
    Ok(step.getattr("status")?.eq(status)?
        && output.field("business_action_id")?.eq(key)?
        && verification.field("verified")?.is_true()
        && verification.field("source_binding_verified")?.is_true()
        && id.is_exact_instance_of::<PyInt>()
        && id.eq(params.field("product_id")?)?
        && operation.is_string()
        && operation.eq(params.field("operation_id")?)?
        && data.len()? == 2
        && super::same_fields(
            &calls.get_item(0)?,
            step,
            &[
                "step_id", "node_id", "tool_id", "action", "params", "status", "output",
            ],
        )?)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(catalog_terminal_matches, m)?)?;
    m.add_function(wrap_pyfunction!(authorized_step_matches_plan, m)?)?;
    m.add_function(wrap_pyfunction!(approval_claim_matches, m)?)?;
    m.add_function(wrap_pyfunction!(approved_products, m)?)
}
