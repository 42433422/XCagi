//! XCAGI's business task states are independent of Codex turn completion.
pub const TERMINAL: [&str; 5] = ["succeeded", "failed", "timed_out", "cancelled", "rejected"];

/// Unknown side effects require reconciliation. Generic retry never reopens them.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn task_transition(current: &str, target: &str, retryable: bool) -> bool {
    let waiting = matches!(
        target,
        "waiting_approval" | "waiting_input" | "waiting_auth"
    );
    let stop = matches!(target, "blocked" | "cancelled");
    match current {
        "created" => target == "queued",
        "queued" | "running" => {
            waiting
                || stop
                || matches!(target, "paused" | "failed" | "timed_out")
                || match current {
                    "queued" => matches!(target, "running" | "rejected"),
                    _ => matches!(target, "succeeded" | "unknown"),
                }
        }
        "waiting_approval" | "waiting_auth" | "waiting_input" => {
            stop || matches!(target, "queued" | "paused")
                || current == "waiting_approval" && target == "rejected"
        }
        "paused" => waiting || stop || target == "queued",
        "blocked" => matches!(target, "queued" | "cancelled"),
        "failed" | "timed_out" => retryable && target == "queued",
        _ => false,
    }
}

// Codex codex-client/src/retry.rs::backoff, with the host's configurable
// ceiling. The caller applies its own seeded jitter exactly once.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn task_backoff(attempt: u16, ceiling: f64) -> f64 {
    2f64.powi(i32::from(attempt.saturating_sub(1))).min(ceiling)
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
