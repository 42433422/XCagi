//! Codex validates a live child's parent before returning its status. XCAGI
//! additionally checks the persisted owner, tenant, Mod and original evidence.
use crate::verification::{verification_supports_business_completion, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PyString},
};
type Value<'py> = Bound<'py, PyAny>;
type Text<'py> = Bound<'py, PyString>;
type Scope<'py> = (Text<'py>, Text<'py>, Text<'py>);

macro_rules! attr {
    ($obj:expr, $key:literal) => {
        $obj.getattr(intern!($obj.py(), $key))?
    };
}

#[pyfunction(signature=(run, *, require_tenant=true))]
fn result_scope<'py>(run: &Value<'py>, require_tenant: bool) -> PyResult<Option<Scope<'py>>> {
    let py = run.py();
    let blank = intern!(py, "");
    let metadata = attr!(run, "metadata");
    let raw = dict_field!(metadata.cast::<PyDict>()?, "runtime_context");
    let context = if raw.is_truthy()? {
        raw
    } else {
        PyDict::new(py).into_any()
    };
    let Ok(context) = context.cast::<PyDict>() else {
        return Ok(None);
    };
    let binding = dict_field!(context, "_mod_authorization");
    let mut module = None;
    if binding.is_truthy()? {
        let Ok(binding) = binding.cast::<PyDict>() else {
            return Ok(None);
        };
        let id = dict_field!(binding, "mod_id");
        if id.is_truthy()? {
            module = Some(id.str()?);
        }
    }
    for id in [
        dict_field!(context, "mod_id"),
        dict_field!(context, "active_mod_id"),
    ] {
        if id.is_truthy()? {
            let id = id.str()?;
            if !PyAnyMethods::eq(module.get_or_insert(id.clone()).as_any(), id)? {
                return Ok(None);
            }
        }
    }
    let normalize = |v: Value<'py>| {
        if v.is_truthy()? {
            v.str()
        } else {
            Ok(blank.clone())
        }
    };
    let owner = normalize(attr!(run, "user_id"))?;
    let tenant = normalize(dict_field!(context, "tenant_id"))?;
    Ok(
        (owner.is_truthy()? && (!require_tenant || tenant.is_truthy()?))
            .then(|| (owner, tenant, module.unwrap_or_else(|| blank.clone()))),
    )
}

#[pyfunction]
fn project_children<'py>(
    parent: &Value<'py>,
    read: &Value<'py>,
    scope_of: &Value<'py>,
    resolve: &Value<'py>,
    strict: bool,
    recoverable: &Value<'py>,
) -> PyResult<Row<'py>> {
    let py = parent.py();
    let result = PyDict::new(py);
    let meta = attr!(parent, "metadata").cast_into::<PyDict>()?;
    let Ok(children) = dict_field!(&meta, "child_results").cast_into::<PyDict>() else {
        return Ok(result);
    };
    let project = |key: &Value<'py>| -> PyResult<Option<Row<'py>>> {
        let child = read.call1((key.str()?,))?;
        if child.is_none() {
            return Ok(None);
        }
        let metadata = attr!(child, "metadata").cast_into::<PyDict>()?;
        let context = dict_field!(&metadata, "runtime_context");
        let scope = scope_of.call1((parent, &child))?;
        let contracted = metadata.contains(intern!(py, "subtask_contract"))?;
        if attr!(child, "run_id").ne(key)? || scope.is_none() {
            return Ok(None);
        }
        let Ok(context) = context.cast::<PyDict>() else {
            return Ok(None);
        };
        let parent_id = attr!(parent, "run_id");
        let task = dict_field!(context, "parent_task_id");
        let employee = dict_field!(context, "employee_id");
        if dict_field!(context, "parent_run_id").ne(&parent_id)? {
            return Ok(None);
        }
        if strict && !contracted {
            let saved = dict_field!(&meta, "task_context");
            let task_id = if saved.is_truthy()? {
                dict_field!(saved.cast::<PyDict>()?, "task_id")
            } else {
                py.None().into_bound(py)
            };
            if task.ne(task_id)? || employee.ne(dict_field!(&meta, "admin_employee_id"))? {
                return Ok(None);
            }
        }
        let receipt = resolve.call1((&child, contracted, &children, key))?;
        if receipt.is_none() {
            return Ok(None);
        }
        let (state, contract, work, verified): (Value<'_>, Value<'_>, bool, bool) =
            receipt.extract()?;
        let complete = state.eq(intern!(py, "completed"))?;
        let row = PyDict::new(py);
        row.set_item(intern!(py, "status"), &state)?;
        row.set_item(intern!(py, "execution_state"), &state)?;
        row.set_item(intern!(py, "success"), complete && (verified || !work))?;
        row.set_item(intern!(py, "final_output"), attr!(child, "final_output"))?;
        row.set_item(intern!(py, "source"), intern!(py, "child_run"))?;
        row.set_item(intern!(py, "run_id"), attr!(child, "run_id"))?;
        row.set_item(intern!(py, "parent_run_id"), parent_id)?;
        row.set_item(intern!(py, "parent_task_id"), task)?;
        row.set_item(intern!(py, "tenant_id"), scope.get_item(1)?)?;
        row.set_item(intern!(py, "employee_id"), employee)?;
        if complete {
            row.set_item(intern!(py, "execution_receipt_verified"), true)?;
            row.set_item(intern!(py, "business_effect_verified"), verified)?;
        }
        if !contract.is_none() {
            row.set_item(intern!(py, "task_id"), attr!(contract, "task_id"))?;
            row.set_item(intern!(py, "contract_digest"), attr!(contract, "digest"))?;
        }
        if state.eq(intern!(py, "unknown"))? {
            row.set_item(intern!(py, "requires_reconciliation"), true)?;
            row.set_item(intern!(py, "retryable"), false)?;
        }
        Ok(Some(row))
    };
    // Do not allocate a denial for every valid child. Denials must never
    // expose a foreign identity, even if a historical snapshot contained it.
    for key in children.as_any().try_iter()? {
        let key = key?;
        let row = match project(&key) {
            Ok(Some(row)) => row,
            Err(e) if !e.is_instance(py, recoverable) => return Err(e),
            _ => {
                let row = PyDict::new(py);
                row.set_item(intern!(py, "status"), intern!(py, "unknown"))?;
                row.set_item(intern!(py, "execution_state"), intern!(py, "unknown"))?;
                row.set_item(intern!(py, "success"), false)?;
                row.set_item(intern!(py, "final_output"), PyDict::new(py))?;
                row.set_item(intern!(py, "source"), intern!(py, "child_run_unavailable"))?;
                row.set_item(intern!(py, "retryable"), false)?;
                row.set_item(intern!(py, "requires_reconciliation"), true)?;
                row.set_item(intern!(py, "parent_run_id"), attr!(parent, "run_id"))?;
                row
            }
        };
        result.set_item(key, row)?;
    }
    Ok(result)
}

#[pyfunction]
fn audit_evidence<'py>(
    run: &Value<'py>,
    active: &Row<'py>,
    settled: bool,
    encode: &Value<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let py = run.py();
    let rows = PyList::empty(py);
    for call in attr!(run, "tool_calls").try_iter()? {
        let call = call?;
        let step = attr!(call, "step_id");
        let id = attr!(call, "call_id");
        let (current, fact) = match active.get_item(&step)? {
            Some(pair) => {
                let (latest, verified): (Value<'_>, bool) = pair.extract()?;
                let current = !latest.is_none() && attr!(latest, "call_id").eq(&id)?;
                let fact = current
                    && verified
                    && verification_supports_business_completion(&dict_field!(
                        attr!(call, "metadata").cast_into::<PyDict>()?,
                        "verification"
                    ))?;
                (current, fact)
            }
            None => (false, false),
        };
        let proof = if fact {
            intern!(py, "verified")
        } else if current && settled {
            intern!(py, "contract_checked")
        } else {
            intern!(py, "unverified")
        };
        let (payload, raw, display, size): (Value<'_>, Value<'_>, Value<'_>, usize) =
            encode.call1((attr!(call, "output"),))?.extract()?;
        let row = PyDict::new(py);
        row.set_item(intern!(py, "source"), intern!(py, "agent_runs.tool_calls"))?;
        row.set_item(intern!(py, "run_id"), attr!(run, "run_id"))?;
        row.set_item(intern!(py, "step_id"), step)?;
        row.set_item(intern!(py, "call_id"), id)?;
        row.set_item(intern!(py, "tool_id"), attr!(call, "tool_id"))?;
        row.set_item(intern!(py, "action"), attr!(call, "action"))?;
        row.set_item(intern!(py, "current_attempt"), current)?;
        row.set_item(intern!(py, "execution_status"), attr!(call, "status"))?;
        row.set_item(intern!(py, "verification_status"), proof)?;
        row.set_item(intern!(py, "output_sha256"), raw)?;
        row.set_item(intern!(py, "display_sha256"), display)?;
        row.set_item(intern!(py, "serialized_bytes"), size)?;
        row.set_item(intern!(py, "inline_complete"), size <= 16384)?;
        if size <= 16384 {
            row.set_item(intern!(py, "output"), payload)?;
        }
        rows.append(row)?;
    }
    Ok(rows)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(result_scope, m)?)?;
    m.add_function(wrap_pyfunction!(project_children, m)?)?;
    m.add_function(wrap_pyfunction!(audit_evidence, m)?)
}
