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

/// A setup probe is distinct from the queued business turn. Never infer
/// that the latter did not start from a failed probe alone.
pub fn queue_verdict<R: crate::outcomes::Receipt>(
    result: &R,
    runtime: &R,
    verified: impl FnOnce() -> Result<bool, R::Error>,
    open: impl FnOnce() -> Result<bool, R::Error>,
    original: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<&'static str, R::Error> {
    let state = result.field("execution_state")?;
    if state.equals("partial")? && result.marked("model_reconciliation_required")? && verified()? {
        return Ok("partial");
    }
    if open()? {
        return Ok("unknown");
    }
    if result.no("ok")?
        && state.equals("blocked")?
        && result.field("failure_stage")?.equals("runtime_setup")?
        && matches!(
            result.field("error_code")?.string(),
            Some("runtime_qualification_receipt_pending" | "runtime_qualification_receipt_unknown")
        )
        && !result.yes("execution_started")?
        && runtime.no("coordinator_active")?
        && runtime.yes("revoked")?
        && !runtime.marked("model_requests")?
    {
        for key in [
            "reconciliation_required",
            "requires_reconciliation",
            "business_receipts",
            "tool_calls",
            "verified_operations",
            "business_completed",
        ] {
            if result.marked(key)? {
                return Ok("preserve");
            }
        }
        if original()? {
            return Ok("not_started");
        }
    }
    Ok("preserve")
}

/// An owner pause or cancellation already committed to SQL outranks a late worker.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn queue_parent_status<'a>(source: &str, state: &'a str, reconcile: bool) -> Option<&'a str> {
    if !matches!(source, "queued" | "running") {
        return None;
    }
    Some(match state {
        "completed" | "waiting_user" | "running" | "paused" | "cancelled" => state,
        "waiting_input" | "waiting_auth" | "waiting_approval" => "waiting_user",
        "blocked" => "blocked",
        _ if reconcile => "blocked",
        _ => "failed",
    })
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

#[test]
fn interruption_requires_the_original_unstarted_turn() {
    let probe = serde_json::json!({"ok":false, "execution_state":"blocked","failure_stage":"runtime_setup",
        "error_code":"runtime_qualification_receipt_pending"});
    let runtime = serde_json::json!({"coordinator_active":false, "revoked":true});
    let verdict = |open, original| {
        queue_verdict(
            &&probe,
            &&runtime,
            || unreachable!(),
            || Ok(open),
            || Ok(original),
        )
        .unwrap()
    };
    assert_eq!(verdict(false, true), "not_started");
    assert_eq!(verdict(false, false), "preserve");
    assert_eq!(verdict(true, true), "unknown");
    assert_eq!(queue_parent_status("paused", "completed", false), None);
}
