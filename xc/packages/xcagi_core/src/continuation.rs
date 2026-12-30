//! Check surviving steps in order, as in Codex rollout reconstruction.
//! Never probe a later contract after finding a receipt requiring review.
use crate::{
    outcomes::Receipt,
    plan::{same_call, Record},
};

/// Evaluate one bound node. Verification, receipt lookup and fresh
/// authorization are deliberately lazy and stay with the owning repository.
pub fn review<R: Record + Receipt>(
    node: &R,
    step: &R,
    verified: impl FnOnce() -> Result<R, R::Error>,
    reconcile: impl FnOnce(&R) -> Result<bool, R::Error>,
    clean: impl FnOnce(&R) -> Result<bool, R::Error>,
    authorize: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<&'static str, R::Error> {
    const CHANGED: &str = "原计划与执行步骤已变化，不能恢复";
    let Some(status) = step.attribute("status")? else {
        return Ok(CHANGED);
    };
    let completed = status.equals("completed")?;
    let Some(output) = (if completed {
        Some(verified()?)
    } else {
        step.attribute("output")?
    }) else {
        return Ok(CHANGED);
    };
    if reconcile(&output)? {
        return Ok("步骤执行结果尚需人工核对，不能恢复执行");
    }
    if !same_call(node, step)? {
        return Ok(CHANGED);
    }
    if completed {
        if !output.dictionary()? || !output.yes("success")? || !clean(&output)? {
            return Ok("已完成步骤缺少成功回执，需要人工核对");
        }
    } else if !status.equals("skipped")? && !authorize()? {
        return Ok("剩余步骤需要审批或结果核对，请通过原任务审批流程处理");
    }
    Ok("")
}

/// Successful compensation is permanent. Otherwise only the latest receipt
/// for each node may authorize retry. Preserve insertion order for decisions.
pub fn blocked<R: Receipt>(
    meta: &R,
    respect_policy: bool,
    action: impl FnMut(&R) -> Result<R, R::Error>,
) -> Result<bool, R::Error> {
    check(
        meta,
        respect_policy,
        action,
        indexmap::IndexMap::new,
        |latest, id: R, row| {
            let Some(key) = id.string() else {
                return Ok(false);
            };
            latest.insert(key.to_owned(), row);
            Ok(true)
        },
        indexmap::IndexMap::into_values,
    )
}

fn check<R: Receipt, T, I: IntoIterator<Item = R>>(
    meta: &R,
    respect_policy: bool,
    mut action: impl FnMut(&R) -> Result<R, R::Error>,
    create: impl FnOnce() -> T,
    mut save: impl FnMut(&mut T, R, R) -> Result<bool, R::Error>,
    values: impl FnOnce(T) -> I,
) -> Result<bool, R::Error> {
    if !meta.is_object() || meta.marked("compensated_node_ids")? {
        return Ok(true);
    }
    let history = meta.field("compensation_results")?;
    let failure = meta.field("compensation_failure")?;
    if history.truthy()? || failure.truthy()? {
        let mut latest = create();
        if history.truthy()?
            && (!history.is_list()
                || history.any(|row| {
                    let id = row.field("node_id")?;
                    Ok(!id.is_string() || row.yes("success")? || !save(&mut latest, id, row)?)
                })?)
        {
            return Ok(true);
        }
        let mut unresolved = |row: &R| -> Result<bool, R::Error> {
            let value = action(row)?;
            Ok(value.equals("reconcile")? || value.equals("resume")?)
        };
        if failure.truthy()? && (!failure.is_object() || unresolved(&failure)?) {
            return Ok(true);
        }
        for row in values(latest) {
            if !row.marked("outcome")? || unresolved(&row)? {
                return Ok(true);
            }
        }
    }
    Ok(respect_policy && meta.marked("non_retryable")?
        || meta.field("recovery")?.field("state")?.string()
            == Some("manual_reconciliation_required"))
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use crate::outcomes::{execution_outcome, result_error};
    use crate::plan::{continuation_allowed, plan_approvals, plan_bindings};
    use pyo3::{intern, prelude::*, types::PyDict};
    type Value<'py> = Bound<'py, PyAny>;
    type Readers<'py> = (Value<'py>, Value<'py>, Value<'py>, Value<'py>);

    // Recheck the original graph before inspecting step contracts. Never
    // consult the current registry for a compensated or unsettled attempt.
    #[pyfunction]
    fn continuation_error<'py>(
        run: &Value<'py>,
        approved: &Value<'py>,
        checkpoint: &Value<'py>,
        checks: (Value<'py>, Value<'py>, Value<'py>),
        readers: Readers<'py>,
    ) -> PyResult<&'static str> {
        let (unresolved, decode, validate) = checks;
        let py = run.py();
        let meta = run.getattr(intern!(py, "metadata"))?;
        let get =
            |key: &Bound<'py, pyo3::types::PyString>| meta.call_method1(intern!(py, "get"), (key,));
        if get(intern!(py, "compensated_node_ids"))?.is_truthy()? {
            return Ok("原任务已有核验通过的补偿，不能复用已撤销的步骤；请按当前业务状态新建任务");
        }
        if unresolved.call1((run,))?.is_truthy()? {
            return Ok(crate::lifecycle::UNSETTLED);
        }
        let trace = get(intern!(py, "trace_mode"))?;
        if trace.is_truthy()?
            && trace
                .str()?
                .to_string_lossy()
                .starts_with("legacy_planner_run")
        {
            return Ok("旧执行观察记录不能自动续跑，需要人工核对");
        }
        let plan = decode.call1((get(intern!(py, "plan"))?,))?;
        let id = intern!(py, "plan_id");
        if plan.is_none()
            || !plan.getattr(intern!(py, "nodes"))?.is_truthy()?
            || validate.call1((&plan,))?.is_truthy()?
            || plan.getattr(id)?.ne(run.getattr(id)?)?
        {
            return Ok("持久化计划缺失或无效，不能自动恢复");
        }
        continuation_steps(
            run,
            &plan,
            approved.extract()?,
            checkpoint.extract()?,
            readers,
        )
    }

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
            let error = super::review(
                &node,
                &step,
                || verified.call1((run, &step)),
                |output| Ok(execution_outcome(&envelopes.call1((output,))?, false, false)?.3),
                |output| Ok(result_error(&envelopes.call1((output,))?)?.is_empty()),
                || {
                    let spec = lookup.call1((
                        step.getattr(intern!(py, "tool_id"))?,
                        step.getattr(intern!(py, "action"))?,
                    ))?;
                    continuation_allowed(&node, &step, &spec, &ids, safe, approved, checkpoint)
                },
            )?;
            if !error.is_empty() {
                return Ok(error);
            }
        }
        Ok("")
    }

    #[pyfunction]
    fn continuation_blocked<'py>(
        meta: &Bound<'py, PyDict>,
        respect_policy: bool,
        decide: &Value<'py>,
    ) -> PyResult<bool> {
        super::check(
            meta.as_any(),
            respect_policy,
            |receipt| decide.call1((receipt,))?.get_item("recovery_action"),
            || PyDict::new(meta.py()),
            |latest, id, row| latest.set_item(id, row).map(|_| true),
            |latest| latest.iter().map(|(_, v)| v),
        )
    }
    native_functions!(pub(crate) register; continuation_steps, continuation_blocked, continuation_error);
}
#[test]
fn uncertain_receipt_vetoes_authorization() {
    use serde_json::json;
    let step = &json!({"status":"running","output":{"outcome":"unknown"}});
    assert!(!review(
        &step,
        &step,
        || panic!(),
        |value| Ok(crate::outcomes::execution_facts(value, false).3),
        |_| panic!(),
        || panic!()
    )
    .unwrap()
    .is_empty());
    let meta = &json!({"compensation_results":[{"node_id":"x","success":true},{"node_id":"x","outcome":"failed"}]});
    assert!(blocked(&meta, true, |_| panic!()).unwrap());
}
