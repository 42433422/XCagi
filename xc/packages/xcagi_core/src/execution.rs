//! Codex ToolOrchestrator distinguishes rejection, timeout and lost workers.
//! XCAGI additionally fences uncertain effects before normalizing a receipt.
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
