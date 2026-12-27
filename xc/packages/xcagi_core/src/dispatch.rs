//! Workers yield receipts. Only an unambiguous completion may close the queue.
use crate::{
    queue::VERIFY,
    task::{task_state, WAITING},
};

/// None is an unresolved effect. An empty pending state is a settled receipt.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn dispatched_state<'a>(
    status: &'a str,
    exact: bool,
    clarify: bool,
    pending: Option<&'a str>,
) -> (&'a str, &'a str) {
    const INCOMPLETE: (&str, &str) = ("unknown", "worker_incomplete_state");
    match pending {
        None => VERIFY,
        Some("") if exact && status == "waiting_user" && clarify => ("waiting_input", ""),
        Some("") => match task_state("agent", status) {
            None | Some("created" | "queued" | "running") => INCOMPLETE,
            Some("unknown") => VERIFY,
            Some(state) => (state, ""),
        },
        Some(s) if !WAITING.contains(&s) => INCOMPLETE,
        Some(_) if exact && matches!(status, "cancelled" | "rejected") => (status, ""),
        Some(s) => (s, ""),
    }
}

/// No replacement code means preserve the host's original error verbatim.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn xiaox_outcome(
    state: &str,
    unknown: bool,
    complete: bool,
    token: bool,
    input: bool,
    error: bool,
) -> (&str, Option<&'static str>) {
    match state {
        _ if unknown => (VERIFY.0, Some(VERIFY.1)),
        "cancelled" | "rejected" => (state, Some("")),
        "completed" if complete => ("succeeded", Some("")),
        "waiting_user" if token => ("waiting_auth", Some("")),
        "waiting_user" if input => ("waiting_input", Some("")),
        // Running without a lease is the existing child-continuation marker.
        "waiting_user" | "running" => ("waiting_approval", Some("")),
        "failed" if !error => ("failed", Some("xiaox_request_failed")),
        s if s == "failed" || WAITING.contains(&s) => (s, None),
        _ => (VERIFY.0, Some(VERIFY.1)),
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn cross_module_outcome(
    status: &str,
    executed: bool,
    checkpoint: bool,
    success: Option<bool>,
) -> (&'static str, &'static str) {
    match success {
        _ if !executed => VERIFY,
        Some(true) if status == "completed" => ("succeeded", ""),
        Some(false) if status == "rejected" || !checkpoint => ("failed", "approval_rejected"),
        Some(false) if status == "failed" => ("failed", "cross_module_failed"),
        _ => VERIFY,
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn execution_rollup(states: Vec<String>, coordinating: bool) -> Option<&'static str> {
    let has = |label| states.iter().any(|s| s == label);
    let done = has("completed");
    let active = ["running", "waiting", "paused", "queued"];
    let stopped = ["failed", "cancelled"];
    match active.into_iter().chain(stopped).find(|&s| has(s)) {
        _ if has("unknown") => Some("unknown"),
        _ if coordinating => Some("running"),
        _ if states.is_empty() => None,
        _ if has("partial") || done && stopped.into_iter().any(has) => Some("partial"),
        Some(s) => Some(s),
        _ if !done => Some("not_started"),
        _ if has("not_started") => Some("partial"),
        _ => Some("completed"),
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn progress_units(states: Vec<String>) -> (usize, usize, usize) {
    let (mut completed, mut settled, mut current) = (0, 0, states.len());
    for (i, status) in states.iter().enumerate() {
        completed += usize::from(status == "completed");
        if matches!(status.as_str(), "completed" | "failed" | "skipped") {
            settled += 1;
        } else {
            current = current.min(i + 1);
        }
    }
    (completed, settled, current)
}
