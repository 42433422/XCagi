//! Codex RetryOn::should_retry adapted to XCAGI error codes and durable effect receipts.
pub const RETRYABLE: [&str; 3] = ["timeout", "upstream_unavailable", "rate_limited"];
pub(crate) const VERIFY: (&str, &str) = ("unknown", "needs_verification");

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn queue_claim(
    recovered: bool,
    unverified: bool,
    exhausted: bool,
) -> (&'static str, &'static str) {
    match (recovered, unverified, exhausted) {
        (false, _, _) => ("running", "worker_claimed"),
        (_, true, _) => VERIFY,
        (_, _, true) => ("failed", "retries_exhausted"),
        _ => ("running", "worker_reclaimed"),
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn queue_settle<'a>(
    target: &'a str,
    code: &'a str,
    within_budget: bool,
    open: bool,
) -> (&'a str, &'a str) {
    match target {
        "succeeded" => (target, code),
        "unknown" => VERIFY,
        _ if open => VERIFY,
        "failed" if within_budget && RETRYABLE.contains(&code) => ("queued", code),
        "failed" if code == "timeout" => ("timed_out", code),
        _ => (target, code),
    }
}

/// An empty target is an idempotent observation. Unknown tokens are never a no-op.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn queue_transition(source: &str, target: &str) -> Option<&'static str> {
    use crate::task::{task_state, task_transition};
    let source = task_state("execution", source)?;
    let target = task_state("execution", target)?;
    if source == target {
        Some("")
    } else {
        task_transition(source, target, false).then_some(target)
    }
}

#[test]
fn verification_precedes_retry_and_exhaustion() {
    assert_eq!(queue_claim(true, true, true), VERIFY);
    assert_eq!(queue_settle("failed", "timeout", true, true), VERIFY);
    assert_eq!(
        queue_settle("failed", "timeout", false, false).0,
        "timed_out"
    );
    assert_eq!(queue_settle("failed", "timeout", true, false).0, "queued");
}
