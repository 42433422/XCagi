//! Codex 0.171.0 thread_spawn and agent/control/spawn separate the role from
//! the parent and validate the owner on resume. XCAGI persists the assignment
//! in the existing SQL run, never in a second agent registry.
use crate::verification::Row;
use pyo3::{
    prelude::*,
    types::{PyDict, PyInt, PyString},
};

const COMMON: &str = "user_id actor_id tenant_id mod_id active_mod_id _actor_authorization \
    _mod_authorization session_id conversation_id _conversation_revision workspace_id";
const ROLE: &str = "employee_id employee_tool_allowlist _employee_gate_contract workspace_root";
const GRANTS: &str = "_credential_authorization _employee_event_binding";
const LINEAGE: &str = "parent_run_id parent_task_id root_run_id";

/// Preserve the existing serialized identity, including absent optional grants.
#[pyfunction]
fn thread_identity<'py>(context: &Row<'py>, owner: &Bound<'py, PyAny>) -> PyResult<Row<'py>> {
    let identity = PyDict::new(context.py());
    identity.set_item("owner", owner)?;
    for fields in [COMMON, ROLE, LINEAGE, GRANTS] {
        for key in fields.split_ascii_whitespace() {
            if let Some(value) = context.get_item(key)? {
                identity.set_item(key, value)?;
            } else if fields != GRANTS {
                identity.set_item(key, context.py().None())?;
            }
        }
    }
    Ok(identity)
}

/// A child has its own tool scope. Only its actor and conversation must
/// match the parent. A follow-up must address the original employee step.
#[pyfunction]
fn thread_owner_patch<'py>(
    stored: &Row<'py>,
    request: &Row<'py>,
    ancestor: bool,
) -> PyResult<Option<Row<'py>>> {
    let patch = PyDict::new(request.py());
    let roles = if ancestor { "" } else { ROLE };
    for fields in [COMMON, GRANTS, "local_user_id", roles] {
        for key in fields.split_ascii_whitespace() {
            let old = stored.get_item(key)?;
            let new = request.get_item(key)?;
            let valid_id = |value: &Bound<'_, PyAny>| {
                value.is_exact_instance_of::<PyInt>() || value.is_exact_instance_of::<PyString>()
            };
            let matches = match (&old, &new) {
                (Some(a), Some(b))
                    if matches!(key, "user_id" | "tenant_id") && valid_id(a) && valid_id(b) =>
                {
                    a.str()?.as_any().eq(b.str()?)?
                }
                (Some(a), Some(b)) => a.eq(b)?,
                (Some(v), None) | (None, Some(v)) => v.is_none(),
                _ => true,
            };
            if !matches {
                return Ok(None);
            }
            if let Some(value) = new {
                patch.set_item(key, value)?;
            }
        }
    }
    if !ancestor
        && dict_field!(stored, "employee_id").is_truthy()?
        && dict_field!(stored, "parent_run_id").is_truthy()?
    {
        // On resume only SQL supplies the lineage. Never merge caller hints.
        for key in ["step_id", "node_id"] {
            if let Some(value) = request.get_item(key)? {
                if value.ne(stored.get_item(key)?)? {
                    return Ok(None);
                }
            }
        }
    }
    Ok(Some(patch))
}

/// A retry of an employee step has the same correlation even if the
/// conversation has moved on. Sibling steps never share a turn.
#[pyfunction]
fn employee_thread_context<'py>(
    context: &Row<'py>,
    employee: &Bound<'py, PyString>,
    digest: &Bound<'py, PyAny>,
    workspace: Option<&Bound<'py, PyAny>>,
) -> PyResult<Row<'py>> {
    let ctx = context.copy()?;
    ctx.set_item("employee_id", employee)?;
    ctx.set_item("source", "employee_runtime")?;
    if let Some(root) = workspace {
        ctx.set_item("workspace_root", root)?;
    }
    let mut step = dict_field!(context, "step_id");
    if !step.is_truthy()? {
        step = dict_field!(context, "node_id");
    }
    let run = dict_field!(context, "run_id");
    if step.is_truthy()? && run.is_truthy()? {
        ctx.set_item("parent_run_id", run)?;
    }
    let parent = dict_field!(&ctx, "parent_run_id");
    if parent.is_truthy()? && step.is_truthy()? {
        let id = digest.call1(((parent, employee, step),))?;
        ctx.set_item("turn_id", format!("employee_{id}"))?;
    } else if !dict_field!(context, "turn_id").is_truthy()? {
        let request = dict_field!(context, "client_request_id");
        if request.is_truthy()? {
            ctx.set_item("turn_id", request)?;
        }
    }
    Ok(ctx)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(thread_owner_patch, m)?)?;
    m.add_function(wrap_pyfunction!(thread_identity, m)?)?;
    m.add_function(wrap_pyfunction!(employee_thread_context, m)?)
}
