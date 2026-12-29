//! XCAGI's business task states are independent of Codex turn completion.
pub const WAITING: [&str; 5] = [
    "waiting_approval",
    "waiting_input",
    "waiting_auth",
    "paused",
    "blocked",
];
pub const TERMINAL: [&str; 5] = ["succeeded", "failed", "timed_out", "cancelled", "rejected"];

// Planning and repair stay inside the admitted attempt. Status tokens come
// from distinct protocols, so a ticket alias must never authorize an agent.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn task_state(module: &str, status: &str) -> Option<&'static str> {
    Some(match (module, status) {
        ("agent", "planning" | "retrying") | ("agent" | "execution", "claimed") => "running",
        ("agent", "waiting_user") | ("workflow" | "employee", "awaiting_approval") => {
            "waiting_approval"
        }
        ("workflow" | "employee", "pending") | ("employee", "accepted") | ("ticket", "open") => {
            "queued"
        }
        ("agent" | "employee" | "execution", "completed")
        | ("employee", "success")
        | ("ticket", "resolved") => "succeeded",
        ("execution", "outcome_unknown") => "unknown",
        ("agent" | "workflow" | "employee" | "ticket" | "execution", _) => {
            return ["created", "queued", "running", "unknown"]
                .into_iter()
                .chain(WAITING)
                .chain(TERMINAL)
                .find(|&s| s == status);
        }
        _ => return None,
    })
}

/// A repeated ledger observation is idempotent only after both tokens resolve.
/// An unrecognized status differs from a known but forbidden transition.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn adapted_task_transition(
    module: &str,
    current: &str,
    target: &str,
    retryable: bool,
) -> Option<bool> {
    let current = task_state(module, current)?;
    let target = task_state(module, target)?;
    Some(current == target || task_transition(current, target, retryable))
}

/// Unknown side effects require reconciliation. Generic retry never reopens them.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn task_transition(current: &str, target: &str, retryable: bool) -> bool {
    let waiting = WAITING.contains(&target) && current != target;
    match current {
        "created" => target == "queued",
        "queued" | "running" => {
            waiting
                || matches!(target, "cancelled" | "failed" | "timed_out")
                || match current {
                    "queued" => matches!(target, "running" | "rejected"),
                    _ => matches!(target, "succeeded" | "unknown"),
                }
        }
        "paused" => waiting || matches!(target, "queued" | "cancelled"),
        "blocked" => matches!(target, "queued" | "cancelled"),
        gate if WAITING.contains(&gate) => {
            matches!(target, "queued" | "paused" | "blocked" | "cancelled")
                || gate == "waiting_approval" && target == "rejected"
        }
        "failed" | "timed_out" => retryable && target == "queued",
        _ => false,
    }
}

/// Like Codex tools/orchestrator.rs, a new attempt still needs its own authority.
/// The existing host decides verification, never the submitted status alone.
#[rustfmt::skip]
pub fn recovery<R: crate::outcomes::Receipt>(
    state: &str, verified: bool, receipt: &R, read: bool,
    rejected: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<(&'static str, Vec<&'static str>), R::Error> {
    use crate::agent_turn::{ACTIVE, WAITING};
    let actions = ["task_evidence", "capability_search", "execute_action"];
    let disposition = match state {
        _ if verified => return Ok(("continue_remaining_plan", actions[1..].to_vec())),
        "waiting_auth" => "renew_authorization",
        s if WAITING.contains(&s) && receipt.marked("needs_user_input")? => "await_user_input",
        s if WAITING.contains(&s) => "await_approval",
        s if ACTIVE.contains(&s) || receipt.field("status")?.equals("claimed")? => "await_original_result",
        s if crate::runtime_receipts::settled_failure(s, receipt, read, rejected)? =>
            return Ok(("replan_remaining", actions.to_vec())),
        _ => "reconcile_original",
    };
    Ok((disposition, actions[..1].to_vec()))
}

#[cfg(feature = "python")]
use pyo3::prelude::*;

#[cfg(feature = "python")]
#[pyfunction(name = "receipt_recovery_choices")]
pub(crate) fn receipt_recovery(
    state: &Bound<'_, PyAny>,
    verified: bool,
    receipt: &Bound<'_, PyAny>,
    read: bool,
    rejected: &Bound<'_, PyAny>,
) -> PyResult<(&'static str, Vec<&'static str>)> {
    let state = state.extract().unwrap_or_default();
    recovery(state, verified, receipt, read, || {
        rejected.call1((receipt,))?.is_truthy()
    })
}

// Codex codex-client/src/retry.rs::backoff, with the host's configurable
// ceiling. The caller applies its own seeded jitter exactly once.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn task_backoff(attempt: u16, ceiling: f64) -> f64 {
    backoff(i32::from(attempt.saturating_sub(1)), 1., 2., ceiling)
}

pub(crate) fn backoff(step: i32, base: f64, factor: f64, ceiling: f64) -> f64 {
    (base * factor.powi(step)).min(ceiling)
}

#[test]
fn retries_do_not_reopen_unknown_effects() {
    assert!(!task_transition("unknown", "queued", true));
    assert!(!task_transition("running", "queued", true));
    assert!(!task_transition("failed", "queued", false));
    assert!(task_transition("failed", "queued", true));
    assert_eq!(task_backoff(1, 30.0), 1.0);
    assert_eq!(task_backoff(1025, 30.0), 30.0);
}

#[test]
fn ledger_aliases_preserve_attempts_and_approval() {
    let allowed = adapted_task_transition;
    assert_eq!(allowed("agent", "planning", "retrying", false), Some(true));
    assert_eq!(
        allowed("agent", "waiting_user", "rejected", false),
        Some(true)
    );
    assert_eq!(
        allowed("execution", "outcome_unknown", "queued", true),
        Some(false)
    );
    assert_eq!(allowed("execution", "made_up", "made_up", true), None);
    assert_eq!(allowed("employee", "open", "completed", false), None);
    assert!(!task_transition("running", "running", true));
}
