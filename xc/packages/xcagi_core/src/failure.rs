//! Codex RetryPolicy separates terminal errors from transient faults. XCAGI
//! also requires a read or proof that dispatch never happened before replay.
use crate::{
    outcomes::{message, result_error, scan},
    verification::{flag, Row},
};
use pyo3::{
    prelude::*,
    types::{PyInt, PyList},
};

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

#[pyfunction]
fn http_failure_kind(status: &Bound<'_, PyInt>) -> PyResult<&'static str> {
    if status.as_any().eq(422)? {
        return Ok("invalid_input");
    }
    Ok(
        match crate::permission::tool_http_error(status)?.map(|(code, _)| classify(code)) {
            None | Some("") => "dependency_failure",
            Some(kind) => kind,
        },
    )
}

type Decision = (String, &'static str, String);
#[pyfunction]
fn exception_recovery(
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

#[pyfunction]
fn receipt_recovery(result: &Row<'_>, rows: &Bound<'_, PyList>) -> PyResult<Decision> {
    let mut rank = PRIORITY.len();
    let (mut cancel, mut unknown, mut veto) = (false, false, false);
    let (mut blocked, mut rejected) = (false, false);
    for item in rows.iter() {
        let row = item.cast::<pyo3::types::PyDict>()?;
        if matches!(
            message(row, &["error_type", "exception_type"], "")?.as_str(),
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
        let code = message(row, &["error_code"], "")?;
        let kind = message(row, &["failure_kind"], "")?;
        for label in [classify(&code), kind.as_str()] {
            cancel |= label == "cancelled";
            if let Some(i) = PRIORITY[..rank].iter().position(|k| *k == label) {
                rank = i;
            }
        }
        let code = code.to_lowercase();
        unknown |=
            code.contains("unknown") && !matches!(code.as_str(), "unknown_tool" | "unknown_action");
        veto |= flag(row, "retryable", false)?;
        // A read-only verdict is masked in the aggregate. The handler still
        // owns a pending/error signal, but cannot cancel its parent task.
        if dict_field!(row, "handler").eq("direct_python")? {
            if let Ok(output) = dict_field!(row, "output").cast::<pyo3::types::PyDict>() {
                blocked |= crate::verification::text(output, "status", "blocked")?;
                rejected |= crate::verification::text(output, "status", "rejected")?;
            }
        }
    }
    let kind = match PRIORITY.get(rank) {
        Some(k) => k.to_string(),
        None => message(result, &["failure_kind"], "unclassified")?,
    };
    let (facts, error) = scan(rows, true, true)?;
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
        _ if !rejected
            && (flag(result, "success", true)? || flag(result, "ok", true)?)
            && result_error(rows)?.is_empty() =>
        {
            return Ok((
                String::new(),
                "none",
                message(result, &["outcome"], "completed")?,
            ))
        }
        _ if veto => "stop",
        _ if flag(result, "retryable", true)? => "retry",
        _ => "repair",
    };
    Ok((kind, action, outcome))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(http_failure_kind, m)?)?;
    m.add_function(wrap_pyfunction!(exception_recovery, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_recovery, m)?)
}
