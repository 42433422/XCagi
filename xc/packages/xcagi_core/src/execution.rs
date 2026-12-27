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
        _ if !read_only && !success => "prove_not_executed",
        _ => "preserve",
    }
}
