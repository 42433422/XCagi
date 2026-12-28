//! Codex RetryPolicy separates terminal errors from transient faults. XCAGI
//! also requires a read or proof that dispatch never happened before replay.
use crate::outcomes::{Outcome, Receipt};

const PRIORITY: [&str; 11] = [
    "programming_error",
    "authorization",
    "approval",
    "budget_exhausted",
    "cancelled",
    "resource_exhausted",
    "invalid_input",
    "not_found",
    "rate_limited",
    "transient",
    "dependency_failure",
];

fn classify(code: &str) -> &'static str {
    match code {
        "tool_auth_failure" | "tool_permission_denied" | "mod_authorization_invalid" => {
            "authorization"
        }
        "compensation_approval_required" | "tool_approval_required" => "approval",
        "tool_bad_request" | "tool_result_not_object" | "invalid_tool_timeout" => "invalid_input",
        "tool_not_found" | "unknown_tool" | "unknown_action" => "not_found",
        "tool_rate_limited" | "tool_concurrency_limited" | "tool_rate_limit_unavailable" => {
            "rate_limited"
        }
        "tool_unavailable" | "tool_circuit_open" => "transient",
        "budget_exceeded" | "tool_billing_blocked" | "tool_deadline_expired" => "budget_exhausted",
        "tool_cancelled" | "agent_phase_cancelled" => "cancelled",
        _ => "",
    }
}

pub fn http_failure_kind(status: u16) -> &'static str {
    if status == 422 {
        return "invalid_input";
    }
    match crate::permission::http_error(status).map(|(code, _)| classify(code)) {
        Some(kind) if !kind.is_empty() => kind,
        _ => "dependency_failure",
    }
}

pub type Decision = (String, &'static str, String);
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn exception_recovery(
    kind: String,
    read_only: bool,
    dispatched: bool,
    uncertain: bool,
) -> Decision {
    if uncertain || (dispatched && !read_only) {
        return (kind, "reconcile", "unknown".into());
    }
    let action = match kind.as_str() {
        "transient" | "rate_limited" => "retry",
        "authorization" => "wait_authorization",
        "invalid_input" | "not_found" => "repair",
        _ => "stop",
    };
    (
        kind,
        action,
        if dispatched { "failed" } else { "not_started" }.into(),
    )
}

/// First collect failure metadata across *all* envelopes. Only the second
/// pass may short-circuit on uncertainty, after cancellation and veto facts
/// have been captured. Read optional error details only on a success path.
pub fn recover<R: Receipt, I: IntoIterator<Item = Result<R, R::Error>>>(
    result: &R,
    rows: impl IntoIterator<Item = R>,
    rescan: impl FnOnce() -> Result<I, R::Error>,
    message: impl Fn(&R, &[&str], &str) -> Result<String, R::Error>,
    clean: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<Decision, R::Error> {
    let mut rank = PRIORITY.len();
    let (mut cancel, mut unknown, mut veto) = (false, false, false);
    let (mut blocked, mut rejected) = (false, false);
    for row in rows {
        if matches!(
            message(&row, &["error_type", "exception_type"], "")?.as_str(),
            "TypeError"
                | "AttributeError"
                | "KeyError"
                | "IndexError"
                | "LookupError"
                | "RuntimeError"
                | "AssertionError"
                | "ZeroDivisionError"
                | "OverflowError"
                | "ArithmeticError"
        ) {
            rank = 0;
        }
        let code = message(&row, &["error_code"], "")?;
        let kind = message(&row, &["failure_kind"], "")?;
        for label in [classify(&code), kind.as_str()] {
            cancel |= label == "cancelled";
            if let Some(i) = PRIORITY[..rank].iter().position(|k| *k == label) {
                rank = i;
            }
        }
        let code = code.to_lowercase();
        unknown |=
            code.contains("unknown") && !matches!(code.as_str(), "unknown_tool" | "unknown_action");
        veto |= row.no("retryable")?;
        if row.field("handler")?.equals("direct_python")? {
            let status = row.field("output")?.field("status")?;
            blocked |= status.string() == Some("blocked");
            rejected |= status.string() == Some("rejected");
        }
    }
    let kind = match PRIORITY.get(rank) {
        Some(k) => k.to_string(),
        None => message(result, &["failure_kind"], "unclassified")?,
    };
    let (facts, error) = Outcome::scan_deferred(rescan()?, true, true)?;
    let (wait, pending, uncertain, _) = facts.project();
    if unknown || uncertain {
        return Ok((kind, "reconcile", "unknown".into()));
    }
    let outcome = message(result, &["outcome"], "failed")?;
    if cancel || facts.cancelled {
        return Ok(("cancelled".into(), "stop", outcome));
    }
    let action = match wait {
        "authorization" => "wait_authorization",
        "approval" => "wait_approval",
        "input" => "wait_input",
        "paused" => "resume",
        _ if kind == "authorization" => "wait_authorization",
        _ if kind == "approval" => "wait_approval",
        _ if error.is_some() => return Err(error.unwrap()),
        _ if blocked || !pending.is_empty() => "resume",
        _ if matches!(
            kind.as_str(),
            "programming_error" | "budget_exhausted" | "resource_exhausted"
        ) =>
        {
            "stop"
        }
        _ if matches!(kind.as_str(), "invalid_input" | "not_found") => "repair",
        _ if !rejected && (result.yes("success")? || result.yes("ok")?) && clean()? => {
            return Ok((
                String::new(),
                "none",
                message(result, &["outcome"], "completed")?,
            ))
        }
        _ if veto => "stop",
        _ if result.yes("retryable")? => "retry",
        _ => "repair",
    };
    Ok((kind, action, outcome))
}

// A revision can choose a strategy, never authorize a replay. Local resource
// pressure waits for capacity even when a transport alone could be retried.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn revision_recovery(
    codes: Vec<String>,
    uncertain: bool,
) -> (&'static str, &'static str, String) {
    let mut selected = codes.iter().find(|s| !s.is_empty());
    let mut best = 5;
    if !uncertain {
        for code in &codes {
            let rank = match code.as_str() {
                "permission_denied" | "forbidden" | "unauthorized" | "approval_required"
                | "access_revoked" => 0,
                "invalid_params"
                | "validation_error"
                | "invalid_arguments"
                | "unresolved_param_reference"
                | "schema_validation_failed"
                | "tool_bad_request" => 1,
                "budget_exceeded"
                | "quota_exceeded"
                | "resource_exhausted"
                | "tool_billing_blocked"
                | "rate_limited"
                | "tool_rate_limited"
                | "tool_concurrency_limited"
                | "tool_circuit_open" => 2,
                "temporarily_unavailable"
                | "connection_refused"
                | "service_unavailable"
                | "timeout"
                | "timed_out"
                | "transport_error"
                | "upstream_unavailable"
                | "tool_unavailable"
                | "tool_rate_limit_backend_unavailable" => 3,
                "not_found"
                | "unsupported_operation"
                | "capability_unavailable"
                | "method_not_supported"
                | "permanent_failure"
                | "tool_not_found"
                | "business_rule" => 4,
                _ => continue,
            };
            if rank < best {
                best = rank;
                selected = Some(code);
            }
        }
    }
    let (kind, action) = [
        ("permission", "wait"),
        ("parameter", "repair"),
        ("resource", "wait"),
        ("transient", "retry"),
        ("permanent", "redecompose"),
        ("unknown", if uncertain { "reconcile" } else { "wait" }),
    ][best];
    (
        kind,
        action,
        selected
            .cloned()
            .unwrap_or_else(|| "unclassified_failure".into()),
    )
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{exception_recovery, Decision};
    use crate::{
        outcomes::{message, result_error},
        verification::Row,
    };
    use pyo3::{
        prelude::*,
        types::{PyInt, PyList},
    };
    #[pyfunction]
    fn http_failure_kind(status: &Bound<'_, PyInt>) -> &'static str {
        super::http_failure_kind(status.extract().unwrap_or(u16::MAX))
    }
    #[pyfunction]
    fn receipt_recovery(result: &Row<'_>, rows: &Bound<'_, PyList>) -> PyResult<Decision> {
        super::recover(
            result.as_any(),
            rows.iter(),
            || rows.try_iter(),
            |row, keys, default| message(row.cast()?, keys, default),
            || Ok(result_error(rows)?.is_empty()),
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(super::revision_recovery, m)?)?;
        m.add_function(wrap_pyfunction!(http_failure_kind, m)?)?;
        m.add_function(wrap_pyfunction!(exception_recovery, m)?)?;
        m.add_function(wrap_pyfunction!(receipt_recovery, m)?)
    }
}
#[test]
fn uncertain_writes_do_not_inherit_transport_retries() {
    let kind = http_failure_kind(503);
    assert_eq!(
        exception_recovery(kind.into(), false, true, false).1,
        "reconcile"
    );
    assert_eq!(
        exception_recovery(kind.into(), true, true, false).1,
        "retry"
    );
    use serde_json::json;
    let result = &json!({"retryable":true});
    let rows = [
        json!({"error_code":"tool_unavailable"}),
        json!({"error_code":"tool_auth_failure","state":"partial"}),
    ];
    let decision = recover(
        &result,
        rows.iter(),
        || Ok(rows.iter().map(Ok)),
        |row, keys, fallback| Ok(row[keys[0]].as_str().unwrap_or(fallback).to_owned()),
        || panic!(),
    )
    .unwrap();
    assert_eq!(
        decision,
        ("authorization".into(), "reconcile", "unknown".into())
    );
}

#[test]
fn revision_does_not_retry_unknown_effects_or_bypass_denial() {
    let codes = vec![
        "timeout".into(),
        "forbidden".into(),
        "access_revoked".into(),
    ];
    assert_eq!(
        revision_recovery(codes.clone(), true),
        ("unknown", "reconcile", "timeout".into())
    );
    assert_eq!(
        revision_recovery(codes, false),
        ("permission", "wait", "forbidden".into())
    );
}
