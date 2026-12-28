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
