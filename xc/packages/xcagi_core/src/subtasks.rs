//! Codex wait_agent observes terminal status. XCAGI additionally binds the
//! original SQL call and its frozen evidence before accepting a child effect.
use crate::verification::{flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList},
};

type Value<'py> = Bound<'py, PyAny>;

#[pyfunction]
fn employee_call_matches(
    saved_step: &Value<'_>,
    saved_call: &Value<'_>,
    step: &Value<'_>,
    call: &Value<'_>,
    output: &Value<'_>,
    digest: &Value<'_>,
) -> PyResult<bool> {
    for key in ["step_id", "node_id", "tool_id", "action", "params"] {
        if saved_step.getattr(key)?.ne(step.getattr(key)?)?
            || saved_call.getattr(key)?.ne(call.getattr(key)?)?
        {
            return Ok(false);
        }
    }
    for key in ["call_id", "status", "output"] {
        if saved_call.getattr(key)?.ne(call.getattr(key)?)? {
            return Ok(false);
        }
    }
    let stored = saved_call.getattr("metadata")?.cast_into::<PyDict>()?;
    let live = call.getattr("metadata")?.cast_into::<PyDict>()?;
    let contract = dict_field!(&stored, "verification_contract");
    if !contract.is_truthy()?
        || contract.ne(dict_field!(&live, "verification_contract"))?
        || saved_step.getattr("output")?.ne(output)?
        || saved_call.getattr("output")?.ne(output)?
    {
        return Ok(false);
    }
    // Keep canonical bytes under the host serializer. Hash a matching result only once.
    let expected = digest.call1((output,))?;
    Ok(
        dict_field!(&stored, "verification_output_sha256").eq(&expected)?
            && dict_field!(&live, "verification_output_sha256").eq(expected)?,
    )
}

// Missing optional metadata historically compared like Python dict.get.
macro_rules! same {
    ($a:expr, $b:expr, $($key:literal),+) => {
        $(dict_field!($a, $key).eq(dict_field!($b, $key))?)&&+
    };
}

#[pyfunction]
fn employee_authority_matches(a: &Row<'_>, b: &Row<'_>, canonical: bool) -> PyResult<bool> {
    let auth = same!(
        a,
        b,
        "_actor_authorization",
        "_mod_authorization",
        "_credential_authorization"
    );
    Ok(auth
        && (!canonical
            || (same!(a, b, "user_id", "tenant_id", "mod_id", "active_mod_id")
                && same!(a, b, "session_id", "conversation_id")
                && same!(a, b, "_conversation_revision"))))
}

/// Like Codex owner-validated reload, match the original dispatch before
/// checking authority. A second matching child is ambiguous even if one
/// has changed permissions. Consume all SQL reads before deciding.
#[pyfunction]
fn native_employee_child<'py>(
    children: &Value<'py>,
    parent: &Value<'py>,
    step: &Value<'py>,
    context: &Row<'py>,
    employee: &Value<'py>,
    validate: &Value<'py>,
) -> PyResult<(Option<(Value<'py>, Value<'py>)>, &'static str)> {
    let py = step.py();
    let step_id = step.getattr(intern!(py, "step_id"))?;
    let node_id = step.getattr(intern!(py, "node_id"))?;
    let (mut matched, mut ambiguous) = (None, false);
    for child in children.try_iter()? {
        let child = child?;
        if child.is_none() {
            continue;
        }
        let meta = child
            .getattr(intern!(py, "metadata"))?
            .cast_into::<PyDict>()?;
        if dict_field!(&meta, "runtime_type").ne(intern!(py, "xiaox"))? {
            continue;
        }
        let raw = dict_field!(&meta, "runtime_context");
        let saved = if raw.is_truthy()? {
            raw.cast_into::<PyDict>()?
        } else {
            PyDict::new(py)
        };
        if dict_field!(&saved, "step_id").eq(&step_id)?
            && dict_field!(&saved, "node_id").eq(&node_id)?
        {
            ambiguous |= matched.replace((child, saved)).is_some();
        }
    }
    if ambiguous {
        return Ok((None, "employee_native_child_ambiguous"));
    }
    let Some((child, saved)) = matched else {
        return Ok((None, ""));
    };
    let contract = validate.call1((&child, parent))?;
    let params = step.getattr("params")?.cast_into::<PyDict>()?;
    if contract.getattr("employee_id")?.ne(employee)?
        || dict_field!(&saved, "run_id").ne(parent.getattr("run_id")?)?
        || child.getattr("message")?.ne(dict_field!(&params, "task"))?
        || !employee_authority_matches(&saved, context, false)?
    {
        return Ok((None, "employee_native_scope_changed"));
    }
    Ok((Some((child, contract)), ""))
}

// Only the same assigned start may retain its earlier approval admission.
#[pyfunction]
fn employee_projection_matches(data: &Row<'_>, projected: &Row<'_>, start: bool) -> PyResult<bool> {
    Ok(data.eq(projected)?
        || (start
            && text(data, "execution_state", "waiting_approval")?
            && flag(data, "business_success", false)?
            && same!(data, projected, "source", "employee_id")
            && same!(data, projected, "task_id", "agent_run_id", "plan_id")))
}

#[pyfunction]
fn employee_plan_matches(
    raw: &Value<'_>,
    plan: &Value<'_>,
    steps: &Bound<'_, PyList>,
) -> PyResult<bool> {
    let (Ok(raw), Ok(nodes)) = (raw.cast::<PyList>(), plan.cast::<PyList>()) else {
        return Ok(false);
    };
    if raw.is_empty() || raw.len() != nodes.len() || steps.len() != nodes.len() {
        return Ok(false);
    }
    let py = raw.py();
    let mut parent = PyList::empty(py);
    for (i, ((item, node), step)) in raw.iter().zip(nodes.iter()).zip(steps.iter()).enumerate() {
        let (Ok(item), Ok(node)) = (item.cast::<PyDict>(), node.cast::<PyDict>()) else {
            return Ok(false);
        };
        let mut tool = dict_field!(item, "tool_id");
        let mut action = dict_field!(item, "action");
        if !tool.is_truthy()? {
            let path = dict_field!(item, "tool");
            if let Some((name, op)) = path.extract::<&str>().ok().and_then(|s| s.rsplit_once('.')) {
                tool = name.into_pyobject(py)?.into_any();
                action = op.into_pyobject(py)?.into_any();
            }
        }
        let id = match item.get_item("step_id")? {
            Some(id) => id,
            None => format!("s{}", i + 1).into_pyobject(py)?.into_any(),
        };
        let params = item
            .get_item("params")?
            .unwrap_or_else(|| PyDict::new(py).into_any());
        let deps = item
            .get_item("depends_on")?
            .unwrap_or_else(|| parent.into_any());
        for (key, expected) in [
            (intern!(py, "node_id"), &id),
            (intern!(py, "tool_id"), &tool),
            (intern!(py, "action"), &action),
            (intern!(py, "params"), &params),
            (intern!(py, "depends_on"), &deps),
        ] {
            if step.getattr(key)?.ne(expected)?
                || node
                    .get_item(key)?
                    .map_or_else(|| Ok(!expected.is_none()), |v| v.ne(expected))?
            {
                return Ok(false);
            }
        }
        parent = PyList::new(py, [id])?;
    }
    Ok(true)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(native_employee_child, m)?)?;
    m.add_function(wrap_pyfunction!(employee_call_matches, m)?)?;
    m.add_function(wrap_pyfunction!(employee_authority_matches, m)?)?;
    m.add_function(wrap_pyfunction!(employee_projection_matches, m)?)?;
    m.add_function(wrap_pyfunction!(employee_plan_matches, m)?)
}
