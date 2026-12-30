//! Codex ToolOrchestrator distinguishes rejection, timeout and lost workers.
//! XCAGI additionally fences uncertain effects before normalizing a receipt.
/// Unkeyed writes must stop before opening a replay or business receipt.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_claim_route(
    tool: &str,
    action: &str,
    keyed: bool,
    read_only: bool,
    idempotent: Option<bool>,
) -> &'static str {
    match (tool, action) {
        _ if !keyed && idempotent.is_some() && !read_only => "reject",
        ("conversation_history", "read") => "skip",
        _ if !keyed && !idempotent.unwrap_or(false) => "skip",
        ("customers", "create") => "customer",
        ("document_template", "create" | "update" | "delete") => "template",
        _ => "claim",
    }
}

/// The host rechecks the live mutation policy inside the invocation scopes.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_dispatch_route(
    tool: &str,
    reviewed: bool,
    read_only: bool,
    guarded: bool,
) -> (&'static str, bool) {
    match tool {
        _ if guarded => ("guarded", true),
        _ if reviewed => ("reviewed", !read_only),
        id if !read_only && id.starts_with("mod__") => ("mod_write", true),
        _ => ("registered", !read_only),
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_failure_policy(
    category: &str,
    retryable: bool,
    reconcile: bool,
) -> (&'static str, &'static str, bool) {
    let retry = retryable && category == "transient";
    let strategy = match (reconcile, retry) {
        (true, _) => "reconcile",
        (_, true) => "retry",
        _ => "stop",
    };
    let code = if retry {
        "tool_unavailable"
    } else {
        "tool_exception"
    };
    (code, strategy, retryable && !retry)
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_return(
    timely: bool,
    uncertain: bool,
    http_timeout: bool,
    code: Option<&str>,
) -> &'static str {
    match code {
        Some("tool_worker_exited") => "tool_worker_exited",
        _ if !timely || http_timeout => "tool_timeout_unknown",
        None | Some("tool_worker_incomplete") => "tool_result_unknown",
        _ if uncertain => "tool_result_unknown",
        Some(
            "tool_identity_required"
            | "tool_identity_override"
            | "tool_permission_denied"
            | "tool_contract_unavailable"
            | "tool_scope_unavailable"
            | "catalog_identity_override",
        ) => "query_refusal",
        _ => "receipt",
    }
}

/// A host-attested refusal or admitted child can settle a local attempt, but
/// never erase lost I/O. A failed mutation still requires proof of no effect.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_settlement(
    uncertain: bool,
    admitted: bool,
    read_only: bool,
    success: bool,
    facts: Option<(&str, &str, bool, bool)>,
) -> &'static str {
    match facts {
        _ if uncertain => "unknown",
        None => "preserve",
        Some((wait, ..)) if admitted || !wait.is_empty() => "preserve",
        Some((_, _, _, true)) => "unknown",
        _ if !read_only && !success => "unknown",
        _ => "preserve",
    }
}

/// A receipt can be acknowledged before verification. A user decision parks
/// the step without rewriting the successful call that produced the question.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn step_disposition(
    unknown: bool,
    success: bool,
    pending: bool,
    code: &str,
    question: bool,
) -> (&'static str, &'static str, &'static str) {
    let execution = match code {
        _ if unknown => "unknown",
        _ if success => "succeeded",
        _ if pending => "accepted",
        "tool_timeout_unknown" => "timeout",
        "tool_cancelled" => "cancelled",
        _ => "failed",
    };
    let call = if success || pending {
        "completed"
    } else {
        "failed"
    };
    (
        execution,
        call,
        if success && question {
            "waiting_user"
        } else {
            call
        },
    )
}

/// The ledger owner, source identity and independent readback are checked by
/// the host. Only the three exact terminal price receipts can reach readback.
#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn catalog_receipt_matches(row: &crate::verification::Row<'_>) -> pyo3::PyResult<bool> {
    use crate::verification::{flag, nonempty, text};
    use pyo3::{prelude::*, types::PyBool};
    let current = text(row, "outcome", "success")?;
    let saved = current || text(row, "outcome", "historical_saved")?;
    let fresh = dict_field!(row, "fresh_save");
    Ok((saved || text(row, "outcome", "rejected_no_effect")?)
        && text(
            row,
            "operation_outcome",
            if saved { "saved" } else { "rejected_no_effect" },
        )?
        && flag(row, "success", current)?
        && flag(row, "historical_effect_verified", saved)?
        && flag(row, "current_matches", current)?
        && fresh.is_exact_instance_of::<PyBool>()
        && (current || !fresh.is_truthy()?)
        && flag(row, "retryable", false)?
        && nonempty(row, &["message"])?
        && !dict_field!(row, "reconciliation_required").is_truthy()?
        && !dict_field!(row, "error").is_truthy()?
        && !dict_field!(row, "error_code").is_truthy()?)
}

// Codex RetryOn caps transient attempts. XCAGI also distinguishes a deferred
// admission (safe to request later) from an uncertain effect (never replay).
pub const DEFERRED: [&str; 4] = [
    "tool_rate_limited",
    "tool_rate_limit_backend_unavailable",
    "tool_concurrency_limited",
    "tool_circuit_open",
];

#[cfg(feature = "python")]
pub(crate) use workflow::register;

#[cfg(feature = "python")]
mod workflow {
    use super::DEFERRED;
    use crate::{
        memory_graph::object,
        outcomes::{execution_outcome, message},
        queue,
        runtime_receipts::attr,
        verification::Row,
    };
    use pyo3::{
        exceptions::{PyBaseException, PyConnectionError, PyTimeoutError},
        intern,
        prelude::*,
        types::{PyBool, PyDict, PyFrozenSet, PyList, PySet},
    };

    type Receipt<'py> = (Bound<'py, PyDict>, Vec<String>, bool, bool, bool);

    /// Run within the existing workflow gate. The host owns Python tool I/O,
    /// normalization and exception boundaries, never a second retry loop.
    #[pyfunction]
    fn workflow_attempts<'py>(
        idempotent: bool,
        retries: i64,
        dispatch: &Bound<'py, PyAny>,
        envelopes: &Bound<'py, PyAny>,
    ) -> PyResult<Receipt<'py>> {
        let py = dispatch.py();
        let mut errors = vec![];
        let mut output = PyDict::new(py);
        let mut retryable = idempotent;
        let mut deferred = false;
        let mut unknown = false;
        let mut remaining = if idempotent { retries } else { 0 };
        while remaining >= 0 {
            let reply = dispatch.call0()?;
            if reply.is_instance_of::<PyBaseException>() {
                errors.push(reply.str()?.extract()?);
                retryable &= reply.is_instance_of::<PyConnectionError>()
                    || reply.is_instance_of::<PyTimeoutError>();
            } else {
                output = reply.cast_into::<PyDict>()?;
                let (_, pending, _, reconcile) =
                    execution_outcome(&envelopes.call1((&output,))?, true, false)?;
                unknown = reconcile;
                let requested = dict_field!(&output, "retryable");
                retryable &= !unknown && !requested.is(PyBool::new(py, false));
                if dict_field!(&output, "success").is(PyBool::new(py, true)) {
                    break;
                }
                errors.push(message(&output, &["message", "error"], "未知错误")?);
                let code = message(&output, &["error_code"], "")?;
                if unknown || !pending.is_empty() {
                    retryable = false;
                } else if DEFERRED.contains(&code.as_str()) {
                    deferred = true;
                    retryable = requested.is(PyBool::new(py, true));
                    break;
                } else {
                    retryable &= queue::RETRYABLE.contains(&code.as_str());
                }
            }
            if !retryable {
                break;
            }
            remaining -= 1;
        }
        Ok((output, errors, retryable, deferred, unknown))
    }

    type Obj<'p> = Bound<'p, PyAny>;
    type Bindings<'p> = (Bound<'p, PyList>, Row<'p>, Row<'p>);
    type Hooks<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>);

    // Like Codex tasks::on_task_finished, arbitrate stop / error / completion
    // once, before terminal feedback. Only XCAGI can verify business receipts.
    #[pyfunction]
    fn finish_workflow<'p>(
        host: &Obj<'p>,
        run: &Obj<'p>,
        graph: &Obj<'p>,
        bindings: Bindings<'p>,
        waits: (bool, bool),
        interaction: (Obj<'p>, Obj<'p>, Obj<'p>),
        settlement: Hooks<'p>,
    ) -> PyResult<()> {
        let py = run.py();
        let (steps, by_node, outputs) = bindings;
        let (mut stopped, enterprise) = waits;
        let (clarify, readback, unknown) = interaction;
        let (compensate, verify, reconcile, completed) = settlement;
        // Intern protocol literals only. Re-read host state and methods at each
        // boundary: a save or user hook may replace either one.
        let status = intern!(py, "status");
        let error = intern!(py, "error");
        let blocked = intern!(py, "blocked");
        let add_event = intern!(py, "add_event");
        let save = || {
            attr!(host, "_repo")
                .call_method1(intern!(py, "save"), (run,))
                .map(drop)
        };
        let remember = || {
            host.call_method1(intern!(py, "_remember_run_outcome_for"), (run,))
                .map(drop)
        };
        let context = attr!(graph, "final_context");
        let returned = dict_field!(context.cast::<PyDict>()?, "node_outputs");
        if returned.is_truthy()? {
            for (id, output) in returned.cast::<PyDict>()?.iter() {
                let (Some(step), Ok(row)) = (by_node.get_item(&id)?, output.cast::<PyDict>())
                else {
                    continue;
                };
                if let Ok(outcome) = dict_field!(row, "business_outcome").cast_into::<PyDict>() {
                    outputs.set_item(id, outcome.copy()?)?;
                } else {
                    outputs.set_item(id, row)?;
                }
                if attr!(step, "tool_id").eq(intern!(py, "clarify"))?
                    && dict_field!(row, "requires_confirmation").is_truthy()?
                {
                    clarify.call1((step, row))?;
                    stopped = true;
                }
            }
        }
        if enterprise {
            readback.call0()?;
        }
        if stopped
            || run.getattr(status)?.eq(intern!(py, "waiting_user"))?
            || run.getattr(status)?.eq(blocked)?
        {
            save()?;
            if !run.getattr(status)?.eq(blocked)? {
                return Ok(());
            }
            let recovery = attr!(run, metadata, "recovery");
            if recovery.is_truthy()?
                && recovery
                    .call_method1(intern!(py, "get"), (intern!(py, "state"),))?
                    .eq(intern!(py, "result_pending"))?
            {
                let kw = object!(py;include_execution:true);
                let mut uncertain = false;
                for call in attr!(run, "tool_calls").cast::<PyList>()?.iter() {
                    if unknown
                        .call((attr!(call, "output"),), Some(&kw))?
                        .is_truthy()?
                    {
                        uncertain = true;
                        break;
                    }
                }
                if !uncertain {
                    return Ok(());
                }
            }
            remember()?;
            return save();
        }
        let success = attr!(graph, "success").is_truthy()?;
        let projection = if success {
            let executed = PySet::empty(py)?;
            let ids = dict_field!(
                attr!(graph, "final_context").cast_into::<PyDict>()?,
                "executed"
            );
            if ids.is_truthy()? {
                executed.call_method1(intern!(py, "update"), (ids,))?;
            }
            for step in steps.iter() {
                if step.getattr(status)?.eq(intern!(py, "pending"))?
                    && !executed.contains(attr!(step, "node_id"))?
                {
                    step.setattr(status, intern!(py, "skipped"))?;
                    step.setattr(error, intern!(py, "条件路由未选中该步骤"))?;
                    let identity =
                        object!(py;step_id:attr!(step,"step_id"),node_id:attr!(step,"node_id"));
                    run.call_method1(
                        add_event,
                        (intern!(py, "step.skipped"), step.getattr(error)?, identity),
                    )?;
                }
            }
            if host
                .call_method1(intern!(py, "_apply_requested_control"), (run,))?
                .is_truthy()?
            {
                return Ok(());
            }
            let proof = verify.call1((run,))?;
            if !proof
                .get_item(intern!(py, "accepted"))?
                .is(PyBool::new(py, true))
            {
                run.setattr(status, blocked)?;
                run.setattr(
                    error,
                    intern!(py, "独立结果核验尚未通过，请先核验原执行回执"),
                )?;
                reconcile.call1((run, intern!(py, "result_verification_required")))?;
                attr!(run, "final_output")
                    .set_item(intern!(py, "node_outputs"), completed.call0()?)?;
                save()?;
                remember()?;
                return save();
            }
            run.setattr(status, intern!(py, "completed"))?;
            host.call_method1(intern!(py, "_ingest_confirmed_plan_artifacts"), (run,))?;
            object!(py;verification:proof)
        } else {
            let mut failed = None;
            for step in steps.iter() {
                if step.getattr(status)?.eq(intern!(py, "failed"))? {
                    failed = Some(step);
                    break;
                }
            }
            run.setattr(status, intern!(py, "failed"))?;
            if !run.getattr(error)?.is_truthy()? {
                if let Some(step) = &failed {
                    run.setattr(error, step.getattr(error)?)?;
                } else {
                    let msg = attr!(graph, "message");
                    if msg.is_truthy()? {
                        run.setattr(error, msg)?;
                    } else {
                        run.setattr(error, intern!(py, "workflow graph failed"))?;
                    }
                }
            }
            compensate.call0()?;
            if let Some(step) = failed {
                // Compensation may itself emit a new budget receipt. Charge
                // against the last projected overrun before refreshing costs.
                for event in attr!(run, "events").cast::<PyList>()?.iter().rev() {
                    if attr!(event, "event_type").eq(intern!(py, "budget.exceeded"))? {
                        let payload = attr!(event, "data").cast::<PyDict>()?.copy()?;
                        host.call_method(
                            intern!(py, "_mark_budget_exceeded"),
                            (run, step, payload),
                            Some(&object!(py;node_outputs:&outputs)),
                        )?;
                        return save();
                    }
                }
                object!(py;failure:attr!(step,"step_id"))
            } else {
                object!(py;failure:"")
            }
        };
        attr!(host, "_usage").call_method1(intern!(py, "refresh_run_cost_metadata"), (run,))?;
        attr!(host, "_usage").call_method1(intern!(py, "refresh_repair_metadata"), (run,))?;
        host.call_method(
            intern!(py, "_project_execution"),
            (run, outputs),
            Some(&projection),
        )?;
        if success {
            run.call_method1(
                add_event,
                (
                    intern!(py, "run.completed"),
                    intern!(py, "Agent run 执行完成"),
                    attr!(run, "final_output"),
                ),
            )?;
        }
        attr!(host, "_knowledge").call_method1(intern!(py, "stage_terminal_feedback"), (run,))?;
        save()?;
        remember()?;
        if !success {
            save()?;
        }
        Ok(())
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        let local = queue::RETRYABLE.into_iter().chain(DEFERRED).chain([
            "invalid_params",
            "business_rule",
            "dependency_failed",
            "tool_bad_request",
            "tool_not_found",
            "tool_unavailable",
        ]);
        m.add("WORKFLOW_LOCAL_FAILURES", PyFrozenSet::new(m.py(), local)?)?;
        native_functions!(m; workflow_attempts, finish_workflow)
    }
}
