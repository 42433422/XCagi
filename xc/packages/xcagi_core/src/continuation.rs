//! Replay surviving work only after validating the original run's receipts.
//! Keep host lookups lazy: an earlier uncertain step must stop all later probes.
use crate::outcomes::{execution_outcome, result_error};
use crate::plan::{continuation_allowed, plan_approvals, plan_bindings, same_planned_call};
use crate::verification::{child, flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PyString},
};

type Value<'py> = Bound<'py, PyAny>;
type Readers<'py> = (Value<'py>, Value<'py>, Value<'py>, Value<'py>);

#[pyfunction]
fn continuation_steps<'py>(
    run: &Value<'py>,
    plan: &Value<'py>,
    approved: &str,
    checkpoint: &str,
    readers: Readers<'py>,
) -> PyResult<&'static str> {
    let (frontier, verified, envelopes, lookup) = readers;
    let py = run.py();
    let nodes = plan.getattr("nodes")?;
    let Some(steps) = plan_bindings(&nodes, &run.getattr("steps")?)? else {
        return Ok("计划与执行步骤不一致，不能恢复");
    };
    let metadata = plan.getattr("metadata")?;
    let Some(ids) = plan_approvals(metadata.cast()?, Some(&steps))? else {
        return Ok("持久化审批节点清单无效，不能恢复");
    };
    let safe = frontier.call1((run,))?.extract::<bool>()?;
    for node in nodes.try_iter()? {
        let node = node?;
        let step = steps
            .as_any()
            .get_item(node.getattr(intern!(py, "node_id"))?)?;
        let status = step.getattr(intern!(py, "status"))?;
        let completed = status.eq("completed")?;
        let output = if completed {
            verified.call1((run, &step))?
        } else {
            step.getattr(intern!(py, "output"))?
        };
        let rows = || envelopes.call1((&output,));
        if execution_outcome(&rows()?, false, false)?.3 {
            return Ok("步骤执行结果尚需人工核对，不能恢复执行");
        }
        if !same_planned_call(&node, &step)? {
            return Ok("原计划与执行步骤已变化，不能恢复");
        }
        if completed {
            if !flag(output.cast()?, "success", true)? || !result_error(&rows()?)?.is_empty() {
                return Ok("已完成步骤缺少成功回执，需要人工核对");
            }
        } else if !status.eq("skipped")? {
            let spec = lookup.call1((
                step.getattr(intern!(py, "tool_id"))?,
                step.getattr(intern!(py, "action"))?,
            ))?;
            if !continuation_allowed(&node, &step, &spec, &ids, safe, approved, checkpoint)? {
                return Ok("剩余步骤需要审批或结果核对，请通过原任务审批流程处理");
            }
        }
    }
    Ok("")
}

/// A successful compensation is permanent. For other attempts only the
/// latest receipt for each node can authorize a retry.
#[pyfunction]
fn continuation_blocked(
    meta: &Row<'_>,
    respect_policy: bool,
    decide: &Value<'_>,
) -> PyResult<bool> {
    if dict_field!(meta, "compensated_node_ids").is_truthy()? {
        return Ok(true);
    }
    let history = dict_field!(meta, "compensation_results");
    let failure = dict_field!(meta, "compensation_failure");
    if history.is_truthy()? || failure.is_truthy()? {
        let latest = PyDict::new(meta.py());
        if history.is_truthy()? {
            let Ok(records) = history.cast::<PyList>() else {
                return Ok(true);
            };
            for row in records {
                let Ok(row) = row.cast::<PyDict>() else {
                    return Ok(true);
                };
                let id = dict_field!(row, "node_id");
                if !id.is_instance_of::<PyString>() || flag(row, "success", true)? {
                    return Ok(true);
                }
                latest.set_item(id, row)?;
            }
        }
        let unresolved = |receipt: &Value<'_>| -> PyResult<bool> {
            let action = decide.call1((receipt,))?.get_item("recovery_action")?;
            Ok(action.eq("reconcile")? || action.eq("resume")?)
        };
        if failure.is_truthy()? && (!failure.is_instance_of::<PyDict>() || unresolved(&failure)?) {
            return Ok(true);
        }
        for (_, row) in latest.iter() {
            if !dict_field!(row.cast::<PyDict>()?, "outcome").is_truthy()? || unresolved(&row)? {
                return Ok(true);
            }
        }
    }
    if respect_policy && dict_field!(meta, "non_retryable").is_truthy()? {
        return Ok(true);
    }
    match child(meta, "recovery")? {
        Some(row) => text(&row, "state", "manual_reconciliation_required"),
        None => Ok(false),
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(continuation_steps, m)?)?;
    m.add_function(wrap_pyfunction!(continuation_blocked, m)?)
}
