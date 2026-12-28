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
        outcomes::{execution_outcome, message},
        queue,
    };
    use pyo3::{
        exceptions::{PyBaseException, PyConnectionError, PyTimeoutError},
        prelude::*,
        types::{PyBool, PyDict, PyFrozenSet},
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
        m.add_function(wrap_pyfunction!(workflow_attempts, m)?)
    }
}
