//! Codex thread_history.rs projects starts and completions onto one item.
//! XCAGI additionally binds each phase to its first authenticated receipt.
use crate::{ITEM_ENDS, TURN_ENDS};

/// Called for both live observations and persisted journal replay. The host
/// verifies identity before this decision and applies changes in its SQL CAS.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn receipt_transition(
    started: bool,
    kind: Option<&str>,
    turn: &str,
    current: &str,
    status: &str,
    digest: &str,
    prior: Option<&str>,
) -> &'static str {
    if let Some(first) = prior {
        // An evolving message draft is never evidence of delivery.
        return if first == digest || (started && kind == Some("agentMessage")) {
            "unchanged"
        } else {
            "conflict"
        };
    }
    if started && (ITEM_ENDS.contains(&current) || TURN_ENDS.contains(&turn)) {
        return "unchanged";
    }
    match crate::observation_status(kind.unwrap_or("turn"), started, Some(status)) {
        Some("inProgress") => "running",
        Some(terminal) => terminal,
        None => "conflict",
    }
}
