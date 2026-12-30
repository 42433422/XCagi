//! XCAGI admission rules. The host owns the SQL snapshot and the commit.
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyKeyError,
    intern,
    prelude::*,
    pybacked::PyBackedStr,
    types::{PyBool, PyDict, PyInt, PySet, PySlice, PyString},
};
use std::collections::{HashMap, HashSet};
pub mod publication;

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
#[rustfmt::skip]
pub(crate) const NATIVE_FAILURES: &[(&str,bool,&str,&str)] = &[
    ("contextWindowExceeded", false, "xiaox_context_limit", "小 X 的上下文达到上限，本轮未完成。"),
    ("sessionBudgetExceeded", false, "xiaox_session_budget", "小 X 的会话预算已用尽，本轮未完成。"),
    ("usageLimitExceeded", false, "xiaox_usage_limit", "模型服务报告用量已达上限，本轮未完成。"),
    ("rateLimitExceeded", false, "xiaox_rate_limit", "模型服务触发限流，本轮未完成。"),
    ("serverOverloaded", false, "xiaox_overloaded", "模型服务暂时过载，本轮未完成。"),
    ("modelNotFound", false, "xiaox_model_missing", "模型服务找不到指定模型，请核对模型配置。"),
    ("unauthorized", false, "xiaox_unauthorized", "模型请求未获授权，请核对原任务的模型授权。"),
    ("badRequest", false, "xiaox_bad_request", "模型服务未接受请求格式，本轮未完成。"),
    ("internalServerError", false, "xiaox_service_error", "模型服务内部出错，本轮未完成。"),
    ("httpConnectionFailed", true, "xiaox_connection_failed", "小 X 的请求连接失败，请核对原任务回执。"),
    ("responseStreamConnectionFailed", true, "xiaox_stream_connection", "小 X 无法建立响应流，请核对原任务回执。"),
    ("responseStreamDisconnected", true, "xiaox_stream_lost", "小 X 的响应流已断开，请核对原任务回执，勿重复提交。"),
    ("responseTooManyFailedAttempts", true, "xiaox_attempt_limit", "小 X 的请求已达到重试上限，请核对原任务回执。"),
];

#[cfg_attr(feature = "python", pyfunction)]
pub fn native_error_kind(variant: &str, structured: bool) -> Option<&'static str> {
    NATIVE_FAILURES
        .iter()
        .find(|e| (e.0, e.1) == (variant, structured))
        .map(|e| e.2)
}

/// CodexErrorInfo has distinct unit and object forms. Only a verified 422
/// can carry XCAGI qualification details. Never retain the provider message.
#[cfg(feature = "python")]
#[pyfunction]
fn native_error_facts<'py>(
    error: &Bound<'py, PyAny>,
    diagnostic: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    use crate::context::View;
    let py = error.py();
    let fields = PyDict::new(py);
    let info = error.field("codexErrorInfo")?;
    if info.is_string() {
        if let Some(kind) = native_error_kind(info.extract()?, false) {
            fields.set_item("native_error_kind", kind)?;
        }
        return Ok(fields);
    }
    let Some(info) = info.cast::<PyDict>().ok().filter(|d| d.len() == 1) else {
        return Ok(fields);
    };
    let Some((variant, details)) = info.iter().next() else {
        return Ok(fields);
    };
    if !variant.is_string() {
        return Ok(fields);
    }
    let Some(kind) = native_error_kind(variant.extract()?, true) else {
        return Ok(fields);
    };
    if !details.is_instance_of::<PyDict>() {
        return Ok(fields);
    }
    fields.set_item("native_error_kind", kind)?;
    let status = details.field("httpStatusCode")?;
    if !status.is_exact_instance_of::<PyInt>() || !status.ge(400)? || !status.le(599)? {
        return Ok(fields);
    }
    fields.set_item("native_http_status", &status)?;
    if !status.eq(422)? {
        return Ok(fields);
    }
    let text = error.field("message")?;
    if !text.is_string() || text.len()? > 8192 {
        return Ok(fields);
    }
    let start: isize = text.call_method1("find", (r#"{"detail":"#,))?.extract()?;
    if start >= 0 {
        let raw = text.get_item(PySlice::new(py, start, isize::MAX, 1))?;
        let detail = diagnostic.call1((raw,))?;
        if !detail.is_none() {
            fields.set_item("native_error_code", detail.get_item(0)?)?;
            let required = detail.get_item(1)?;
            if required.is_truthy()? {
                fields.set_item("native_required_capabilities", required)?;
            }
        }
    }
    Ok(fields)
}

#[cfg(feature = "python")]
#[pyfunction]
fn annotate_native_event<'py>(
    fact: &Bound<'py, PyDict>,
    native: &Bound<'py, PyDict>,
    digest: &Bound<'py, PyAny>,
    diagnostic: &Bound<'py, PyAny>,
) -> PyResult<()> {
    let py = fact.py();
    fact.set_item(intern!(py, "receipt_digest"), digest.call1((native,))?)?;
    if dict_field!(fact, "method").eq("turn/completed")?
        && dict_field!(fact, "status").eq("failed")?
    {
        let fields = native_error_facts(&dict_field!(native, "error"), diagnostic)?;
        fact.update(fields.as_mapping())?;
    }
    if dict_field!(fact, "item_type").eq("mcpToolCall")? {
        let limit = PySlice::new(py, 0, 128, 1);
        for (source, target) in [("server", "tool_id"), ("tool", "action")] {
            match native.get_item(source)? {
                Some(value) if value.is_truthy()? => {
                    fact.set_item(target, value.str()?.get_item(&limit)?)?
                }
                _ => fact.set_item(target, "")?,
            }
        }
    }
    Ok(())
}

#[cfg(feature = "python")]
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use publication::host::*;
    m.add_class::<ReadWindow>()?;
    native_functions!(m;
        host_read_eligible, parallel_read_eligible, published_digest, publish_contracts,
        dispatch_window, remaining_scope_budget, child_budget,
        crate::actionable::execution_message, crate::actionable::gateway_message,
        native_error_kind, native_error_facts, annotate_native_event,
    )
}
