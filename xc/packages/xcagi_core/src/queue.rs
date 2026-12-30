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

#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyString},
};
#[cfg(feature = "python")]
type Object<'py> = Bound<'py, PyAny>;

/// A worker exception proves non-execution only before *any* admission marker.
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn queue_unsubmitted(
    run: &Object<'_>,
    open_effects: bool,
    reconcile: &Object<'_>,
) -> PyResult<bool> {
    let steps = run.getattr("steps")?;
    if !steps.is_truthy()?
        || open_effects
        || run.getattr("tool_calls")?.is_truthy()?
        || run.getattr("artifacts")?.is_truthy()?
        || run.getattr("final_output")?.is_truthy()?
        || reconcile.call1((run,))?.is_truthy()?
    {
        return Ok(false);
    }
    for step in steps.try_iter()? {
        let step = step?;
        if !step.getattr("status")?.eq("pending")?
            || step.getattr("started_at")?.is_truthy()?
            || step.getattr("attempt_count")?.is_truthy()?
            || step.getattr("output")?.is_truthy()?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
type Recovery<'py> = (Vec<Object<'py>>, Option<Vec<Object<'py>>>, bool);

/// As in Codex state/runtime/backfill.rs, reclaiming an expired lease cannot
/// reopen completed work. Validate every interrupted step before changing any.
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn queue_recovery<'py>(
    run: &Object<'py>,
    checkpoint: &Object<'py>,
    lookup: &Object<'py>,
) -> PyResult<Recovery<'py>> {
    let py = run.py();
    let status = intern!(py, "status");
    let running = intern!(py, "running");
    let mut steps = Vec::new();
    for step in run.getattr("steps")?.try_iter()? {
        let step = step?;
        if step.getattr(status)?.eq(running)? {
            steps.push(step);
        }
    }
    if steps.is_empty() {
        return Ok((steps, Some(Vec::new()), false));
    }
    let approved = checkpoint.call1((run,))?;
    for step in &steps {
        if !step.is(&approved) {
            let spec = lookup.call1((step.getattr("tool_id")?, step.getattr("action")?))?;
            if !crate::plan::can_replay(step, &spec)? {
                return Ok((steps, None, false));
            }
        }
    }
    // Keep step order, then original call order, including repeated attempts.
    let key = intern!(py, "step_id");
    let index = PyDict::new(py);
    let mut groups = vec![Vec::new(); steps.len()];
    for (i, step) in steps.iter().enumerate() {
        let id = step.getattr(key)?;
        if steps.len() > 1 && id.is_exact_instance_of::<PyString>() {
            index.set_item(id, i)?;
        }
    }
    for item in run.getattr("tool_calls")?.try_iter()? {
        let call = item?;
        let id = call.getattr(key)?;
        let slot = if index.len() == steps.len() && id.is_exact_instance_of::<PyString>() {
            index
                .get_item(id)?
                .map(|n| n.extract::<usize>())
                .transpose()?
        } else {
            // Single step, duplicate or non-string identifiers: preserve equality.
            let mut slot = None;
            for (i, step) in steps.iter().enumerate() {
                if !id.ne(step.getattr(key)?)? {
                    slot = Some(i);
                    break;
                }
            }
            slot
        };
        if let Some(i) = slot {
            if call.getattr(status)?.eq(running)? {
                groups[i].push(call);
            }
        }
    }
    Ok((
        steps,
        Some(groups.into_iter().flatten().collect()),
        approved.is_truthy()?,
    ))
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
