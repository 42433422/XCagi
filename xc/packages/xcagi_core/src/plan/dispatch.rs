//! Codex ToolOrchestrator::run orders review, attempt and re-review. XCAGI
//! also binds retries to live employee grants and the original business receipt.
use crate::{memory_graph::object, runtime_receipts::attr, verification::Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict},
};

type Obj<'p> = Bound<'p, PyAny>;
type Hooks<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>);
type Reply<'p> = (&'static str, Obj<'p>);

#[pyfunction]
pub(crate) fn dispatch_attempts<'p>(
    host: &Obj<'p>,
    run: &Obj<'p>,
    step: &Obj<'p>,
    request: (Row<'p>, Row<'p>, String),
    authorization: Hooks<'p>,
    receipts: Hooks<'p>,
    repair: (Obj<'p>, Obj<'p>),
) -> PyResult<Reply<'p>> {
    let py = run.py();
    let (context, outputs, approved) = request;
    let (clock, matches, deny, budget) = authorization;
    let (blocked, admitted, verified, terminal) = receipts;
    let (sync, validate) = repair;
    let status = |tag| (tag, py.None().into_bound(py));
    let control = || {
        host.call_method1(intern!(py, "_apply_requested_control"), (run,))?
            .is_truthy()
    };
    let save = || attr!(host, "_repo").call_method1(intern!(py, "save"), (run,));
    let metadata = attr!(run, "metadata").cast_into::<PyDict>()?;
    let dispatch = dict_field!(&metadata, "dispatch");
    let binding = if dispatch.is_truthy()? {
        dict_field!(dispatch.cast::<PyDict>()?, "automatic_continuation")
    } else {
        py.None().into_bound(py)
    };
    let binding = if binding.is_truthy()? {
        Some(binding.cast_into::<PyDict>()?)
    } else {
        None
    };
    let id = attr!(step, "step_id");
    let node = attr!(step, "node_id");
    let tool = attr!(step, "tool_id");
    let action = attr!(step, "action");
    let explicit = id.eq(&approved)? || node.eq(&approved)?;
    let grant = match &binding {
        Some(b) if dict_field!(b, "step_id").eq(&id)? => Some(b),
        _ => None,
    };
    let automatic = grant.is_some();
    let decide = |preview: bool| -> PyResult<Obj<'p>> {
        let kwargs = if let Some(grant) = grant {
            if !clock.call0()?.lt(grant
                .get_item("exp")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("exp"))?)?
                || !matches
                    .call((run, step), Some(&object!(py;receipt:grant)))?
                    .is_truthy()?
            {
                return Ok(py.None().into_bound(py));
            }
            let kw = object!(py;waiting_continuation:true);
            if preview {
                kw.set_item("preview", true)?;
            }
            Some(kw)
        } else {
            None
        };
        host.call_method(
            intern!(py, "auto_execution_decision"),
            (step, &context),
            kwargs.as_ref(),
        )
    };
    let decision = decide(false)?;
    let identity =
        || -> PyResult<Row<'p>> { Ok(object!(py;step_id:&id, tool_id:&tool, action:&action)) };
    if decision.is_none() {
        if automatic || !explicit {
            return Ok(status("approval"));
        }
    } else if automatic
        || !attr!(host, "_repair")
            .call_method1(intern!(py, "can_auto_execute"), (step,))?
            .is_truthy()?
    {
        let event = identity()?;
        let row = decision.cast::<PyDict>()?;
        for key in ["risk", "decision", "reason"] {
            event.set_item(key, row.get_item(key)?)?;
        }
        run.call_method1(
            intern!(py, "add_event"),
            (
                "step.auto_approved",
                format!("自动审批模式按策略授权步骤 {node}"),
                event,
            ),
        )?;
        save()?;
    }
    let scope = format!("{tool}.{action}");
    let mut retry = false;
    loop {
        if retry && automatic && decide(true)?.is_none() {
            return Ok(status("automatic_scope_changed"));
        }
        // A repair can change the payload or outlive its authorization. Do not
        // reserve a second debit until the current actor can still use it.
        let denial = deny.call1((&tool, &action, &context, attr!(step, "params")))?;
        if !denial.is_none() {
            return Ok(("denied", denial));
        }
        if explicit && !matches.call1((run, step))?.is_truthy()? {
            return Ok(status("scope_changed"));
        }
        let cost = host.call_method1(intern!(py, "_step_cost_units"), (step,))?;
        let refused = budget.call(
            (run,),
            Some(&object!(py;additional_cost_units:cost,scope:&scope)),
        )?;
        if !refused.is_none() {
            return Ok(("budget", refused));
        }
        host.call_method(
            intern!(py, "_execute_step"),
            (run, step),
            Some(&object!(py;runtime_context:&context,node_outputs:&outputs)),
        )?;
        if attr!(run, "status").eq("blocked")? {
            return Ok(status("blocked"));
        }
        if blocked.call1((run, step))?.is_truthy()? {
            return Ok(status("unverified"));
        }
        if admitted.call1((run, step))?.is_truthy()? {
            return Ok(("enterprise", verified.call1((run, step))?));
        }
        let output = attr!(step, "output");
        if let Ok(row) = output.cast::<PyDict>() {
            if dict_field!(row, "requires_user_decision").is(PyBool::new(py, true)) {
                let question = dict_field!(row, "question");
                if question.is_truthy()? {
                    return Ok(("question", question));
                }
            }
        }
        if attr!(run, metadata, "non_retryable").is_truthy()? {
            return Ok(("terminal", terminal.call1((run, step))?));
        }
        if control()? {
            return Ok(status("control"));
        }
        if attr!(step, "status").eq("completed")? {
            return Ok(("completed", verified.call1((run, step))?));
        }
        let prepared = host
            .call_method(
                intern!(py, "_prepare_repair_or_retry"),
                (run, step),
                Some(&object!(py;runtime_context:&context)),
            )?
            .is_truthy()?;
        if control()? {
            return Ok(status("control"));
        }
        if !prepared {
            return Ok(status("failed"));
        }
        // Repair may change parameters, never the identity of this attempt.
        if !attr!(step, "step_id").eq(&id)?
            || !attr!(step, "node_id").eq(&node)?
            || !attr!(step, "tool_id").eq(&tool)?
            || !attr!(step, "action").eq(&action)?
        {
            run.setattr("status", "blocked")?;
            run.setattr("error", "修复步骤身份与已审核计划不一致")?;
            return Ok(status("invalid_binding"));
        }
        if !sync
            .call1((step, "受控修复后的参数已写回完整计划"))?
            .is_truthy()?
        {
            return Ok(status("invalid_binding"));
        }
        let repaired = validate.call1((&tool, &action, attr!(step, "params")))?;
        if !attr!(repaired, "ok").is_truthy()? {
            return Ok(("invalid_repair", repaired));
        }
        retry = true;
    }
}
