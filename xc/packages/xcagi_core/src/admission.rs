//! XCAGI admission rules. The host owns the SQL snapshot and the commit.
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyKeyError,
    intern,
    prelude::*,
    pybacked::PyBackedStr,
    types::{PyBool, PyDict, PySet, PyString},
};
use std::collections::{HashMap, HashSet};

/// Adapted from codex-core tools/parallel.rs. A SQL claim rechecks the newest
/// snapshot after each wait and retry. Borrow ids and their cached hashes, and
/// inspect only admission fields, never tool arguments or receipt payloads.
#[cfg(feature = "python")]
#[pyfunction]
pub fn dispatch_window(
    calls: &Bound<'_, PyDict>,
    models: &Bound<'_, PyDict>,
    limits: (usize, usize, usize),
    mut reconcile: bool,
    parallel: bool,
    candidate: Option<&Bound<'_, PyString>>,
) -> PyResult<(usize, usize, &'static str)> {
    let py = calls.py();
    let (limit, tasks, identities) = limits;
    let originals = PySet::empty(py)?;
    let active = PyDict::new(py);
    let mut pending = false;
    let mut blocked = !parallel;
    let task_key = intern!(py, "child_task_id");
    let state_key = intern!(py, "state");
    let receipt_key = intern!(py, "receipt");
    let pending_key = intern!(py, "pending_approval");
    let state = |row: &Bound<'_, PyDict>| {
        row.get_item(state_key)?
            .filter(|v| !v.is_none())
            .map(|s| s.extract::<PyBackedStr>())
            .transpose()
    };
    let mut reserved = false;
    for (_, row) in models {
        match state(row.cast()?)?.as_deref() {
            Some("reserved") => reserved = true,
            Some("unknown") => reconcile = true,
            _ => (),
        }
    }
    for (_, row) in calls {
        let call = row.cast::<PyDict>()?;
        let id = call
            .get_item(task_key)?
            .ok_or_else(|| PyKeyError::new_err("child_task_id"))?;
        let status = state(call)?;
        let receipt = call.get_item(receipt_key)?.filter(|v| !v.is_none());
        if let Some(data) = &receipt {
            if let Some(waiting) = data.cast::<PyDict>()?.get_item(pending_key)? {
                pending |= waiting.is_truthy()?;
            }
        }
        if matches!(
            status.as_deref(),
            Some("completed" | "failed" | "cancelled" | "rejected" | "blocked")
        ) {
            originals.add(id)?;
            continue;
        }
        let fingerprint = call.get_item(intern!(py, "fingerprint"))?;
        let yes = PyBool::new(py, true);
        for key in [intern!(py, "parallel_read"), intern!(py, "read_only")] {
            blocked |= !call.get_item(key)?.is_some_and(|v| v.is(yes));
        }
        blocked |= !matches!(status.as_deref(), Some("claimed" | "submitted"));
        if let Some(receipt) = receipt {
            blocked |= receipt.is_truthy()?;
        }
        if let (Some(input), Some(prior)) = (candidate, &fingerprint) {
            blocked |= prior.eq(input)?;
        }
        if let Some(prior) = active.get_item(&id)? {
            blocked |= prior.ne(&fingerprint)?;
        }
        active.set_item(id, fingerprint)?;
    }
    // A terminal alias alongside an active original must not relax the fence.
    let count = active.len();
    for (id, _) in &active {
        blocked |= originals.contains(&id)?;
        originals.add(id)?;
    }
    let reason = if calls.len() >= identities {
        "receipt_limit"
    } else if originals.len() >= tasks {
        "call_limit"
    } else if reconcile {
        "reconciliation_required"
    } else if reserved {
        "reserved"
    } else if pending {
        "waiting_user"
    } else if count > 0 && (blocked || count >= limit) {
        "call_in_progress"
    } else {
        let slots = (limit - count)
            .min(tasks - originals.len())
            .min(identities - calls.len());
        return Ok((count, slots, ""));
    };
    Ok((count, 0, reason))
}

/// A repair and its original can share ancestors. Charge each scope once per original task.
#[cfg_attr(feature = "python", pyfunction)]
pub fn remaining_scope_budget(
    mut limits: HashMap<String, u128>,
    parents: HashMap<String, Option<String>>,
    charges: HashMap<String, (Vec<String>, u128)>,
) -> Option<u128> {
    for (sources, cost) in charges.values() {
        let mut charged = HashSet::new();
        for source in sources {
            let mut scope = source;
            while let Some(parent) = parents.get(scope) {
                if !charged.insert(scope) {
                    break;
                }
                if let Some(value) = limits.get_mut(scope) {
                    *value = value.saturating_sub(*cost);
                }
                let Some(next) = parent else { break };
                scope = next;
            }
        }
    }
    limits.into_values().min()
}

/// Parallel reads reserve the exact declared cost. Exclusive children leave
/// enough room for the parent to consume the receipt and continue.
#[cfg_attr(feature = "python", pyfunction)]
pub fn child_budget(
    cost: u128,
    parallel: bool,
    used: u128,
    headroom: u128,
    budget: Option<u128>,
    scope: Option<u128>,
) -> (Option<u128>, u128, &'static str) {
    if parallel && cost > 0 && budget.is_none() {
        return (None, 0, "budget_required");
    }
    if scope.is_some_and(|cap| cost > cap) {
        return (None, 0, "scope");
    }
    let available = budget
        .map(|cap| cap.saturating_sub(used))
        .into_iter()
        .chain(scope)
        .min();
    if available.is_some_and(|cap| cost > cap) {
        return (None, 0, "budget_exceeded");
    }
    let capacity = if parallel {
        Some(cost)
    } else {
        available.map(|cap| cap - headroom.min(cap - cost))
    };
    (capacity, capacity.unwrap_or(cost), "")
}

// Codex 0.171.0 app-server-protocol/src/protocol/v2/shared.rs::CodexErrorInfo.
// Only recognized discriminants may reach a receipt. Never copy provider prose.
#[cfg_attr(feature = "python", pyfunction)]
pub fn native_error_kind(variant: &str, structured: bool) -> Option<&'static str> {
    Some(match (variant, structured) {
        ("contextWindowExceeded", false) => "xiaox_context_limit",
        ("sessionBudgetExceeded", false) => "xiaox_session_budget",
        ("usageLimitExceeded", false) => "xiaox_usage_limit",
        ("rateLimitExceeded", false) => "xiaox_rate_limit",
        ("serverOverloaded", false) => "xiaox_overloaded",
        ("modelNotFound", false) => "xiaox_model_missing",
        ("unauthorized", false) => "xiaox_unauthorized",
        ("badRequest", false) => "xiaox_bad_request",
        ("internalServerError", false) => "xiaox_service_error",
        ("httpConnectionFailed", true) => "xiaox_connection_failed",
        ("responseStreamConnectionFailed", true) => "xiaox_stream_connection",
        ("responseStreamDisconnected", true) => "xiaox_stream_lost",
        ("responseTooManyFailedAttempts", true) => "xiaox_attempt_limit",
        _ => return None,
    })
}

#[cfg(feature = "python")]
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dispatch_window, m)?)?;
    m.add_function(wrap_pyfunction!(remaining_scope_budget, m)?)?;
    m.add_function(wrap_pyfunction!(child_budget, m)?)?;
    m.add_function(wrap_pyfunction!(native_error_kind, m)?)
}
