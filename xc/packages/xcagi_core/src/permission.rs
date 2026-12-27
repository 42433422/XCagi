//! Codex core/src/tools/{approvals,orchestrator}.rs check a request before
//! execution. XCAGI binds it to a delegated event and a durable task receipt.
use crate::task::task_state;
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyFrozenSet, PyList, PySet, PyString, PyTuple},
};

type Denial = (&'static str, &'static str);

/// Resolve execution aliases before legacy agents. Unrecognized values
/// remain the caller's original observation in the audit record.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn approval_gate(
    state: &str,
    expired: bool,
    unbound: bool,
) -> Option<(Denial, Option<&'static str>)> {
    let state = task_state("execution", state).or_else(|| task_state("agent", state));
    let denial = match state {
        _ if expired => ("approval_expired", "审批已过期，已拒绝执行"),
        Some("rejected") => ("approval_rejected", "任务已驳回，已拒绝执行"),
        Some("cancelled") => ("approval_cancelled", "任务已取消，已拒绝执行"),
        Some("waiting_approval") => ("approval_required", "任务仍在等待审批，已拒绝执行"),
        _ if unbound => (
            "approval_authority_unavailable",
            "原任务的审批队列未绑定，已拒绝写入",
        ),
        _ => return None,
    };
    Some((denial, state))
}

#[cfg(feature = "python")]
#[pyfunction]
fn review_duty_denial(
    context: &Bound<'_, PyDict>,
    tool: &Bound<'_, PyAny>,
    action: &Bound<'_, PyAny>,
    params: &Bound<'_, PyAny>,
) -> PyResult<Option<Denial>> {
    let py = context.py();
    let authorized = |marker: Option<Bound<'_, PyAny>>| -> PyResult<bool> {
        let Some(row) = marker.as_ref().and_then(|m| m.cast::<PyDict>().ok()) else {
            return Ok(false);
        };
        if params.is_none() {
            return Ok(true);
        }
        let key = intern!(py, "source_event_log_id");
        let expected = PyDict::new(py);
        expected.set_item(key, row.get_item(key)?)?;
        params.eq(expected)
    };
    let file = context.get_item(intern!(py, "_file_review_duty"))?;
    let review = tool.eq("dataset_rag")? && action.eq("review_local_file")?;
    if (file.is_some() || review) && (!review || !authorized(file)?) {
        return Ok(Some((
            "file_duty_review_only",
            "文件审核仅限已委任的原观察记录",
        )));
    }
    if let Some(inventory) = context.get_item(intern!(py, "_inventory_review_duty"))? {
        if !tool.eq("inventory")?
            || !action.eq("replenishment_suggest")?
            || !authorized(Some(inventory))?
        {
            return Ok(Some((
                "inventory_duty_review_only",
                "库存审核委任仅限核对原流水",
            )));
        }
    }
    Ok(None)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_tool_denial(
    raw: &Bound<'_, PyAny>,
    tool: &str,
    action: &str,
) -> PyResult<Option<Denial>> {
    if raw.is_none() {
        return Ok(None);
    }
    if !(raw.is_instance_of::<PyList>()
        || raw.is_instance_of::<PyTuple>()
        || raw.is_instance_of::<PySet>()
        || raw.is_instance_of::<PyFrozenSet>())
    {
        return Ok(Some((
            "employee_allowlist_invalid",
            "员工工具授权无效，已拒绝执行",
        )));
    }
    let scope = format!("{tool}.{action}");
    let mut granted = false;
    let matches = |item: Bound<'_, PyAny>| -> PyResult<bool> {
        let string;
        let name = match item.cast_exact::<PyString>() {
            Ok(name) => name,
            Err(_) => {
                string = item.str()?;
                &string
            }
        };
        Ok(name.to_str().is_ok_and(|s| s == tool || s == scope))
    };
    if let Ok(list) = raw.cast_exact::<PyList>() {
        for item in list.iter() {
            granted |= matches(item)?;
        }
    } else {
        for item in raw.try_iter()? {
            granted |= matches(item?)?;
        }
    }
    Ok((!granted).then_some(("employee_tool_not_granted", "AI 员工未被授权调用该工具")))
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(approval_gate, m)?)?;
    m.add_function(wrap_pyfunction!(review_duty_denial, m)?)?;
    m.add_function(wrap_pyfunction!(employee_tool_denial, m)?)
}

#[test]
fn approval_precedence() {
    assert_eq!(
        approval_gate("waiting_user", false, true).unwrap().1,
        Some("waiting_approval")
    );
    let ((reason, _), _) = approval_gate("rejected", true, true).unwrap();
    assert_eq!(reason, "approval_expired");
    assert_eq!(
        approval_gate("outcome_unknown", false, true).unwrap().1,
        Some("unknown")
    );
    assert_eq!(approval_gate("claimed", false, false), None);
}
