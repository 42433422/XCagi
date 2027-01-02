//! Run the observation transition inside the host's existing generation-checked CAS.
//! As with Codex tools/parallel.rs, completion order alone grants no new attempt.
use super::{detect_tool_loop, WINDOW};
use crate::{context::View, schema::plain_contract_json};
use pyo3::{
    exceptions::{PyTypeError, PyValueError},
    prelude::*,
    sync::PyOnceLock,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
};
type Obj<'p> = Bound<'p, PyAny>;
type Row<'p> = Bound<'p, PyDict>;

fn normalized<'p>(value: Obj<'p>) -> PyResult<Obj<'p>> {
    // A plain JSON tree is already equal to its Python round trip. Keep the
    // original codec for Mod objects, non-string keys, tuples and non-finite data.
    if value.is_instance_of::<PyString>()
        || value.is_instance_of::<PyInt>()
        || value.is_instance_of::<PyFloat>()
        || plain_contract_json(&value)
    {
        return Ok(value);
    }
    let py = value.py();
    static JSON: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    let json = JSON
        .get_or_try_init(py, || py.import("json").map(|m| m.into_any().unbind()))?
        .bind(py);
    let kw = PyDict::new(py);
    kw.set_item("sort_keys", true)?;
    kw.set_item("ensure_ascii", false)?;
    json.call_method("dumps", (&value,), Some(&kw))
        .and_then(|s| json.call_method1("loads", (s,)))
        .or_else(|e| {
            if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) {
                Ok(value.str()?.into_any())
            } else {
                Err(e)
            }
        })
}

fn pattern(history: &Bound<'_, PyList>) -> PyResult<Option<&'static str>> {
    // Compare Python tuples directly, including Python's numeric equality.
    // Opaque legacy digests remain in the window but cannot form pairs.
    let keys = PyList::empty(history.py());
    let mut rows = Vec::with_capacity(history.len());
    for item in history.iter() {
        if item.is_string() {
            continue;
        }
        let action = dict_field!(item.cast::<PyDict>()?, "action");
        let name = text(&action, &["tool"])?;
        let args = normalized(action.field("arguments")?)?;
        let error = item.field("error")?;
        let failed = error.is_truthy()?;
        keys.append((&name, &args))?;
        let a = keys.index(keys.get_item(keys.len() - 1)?)?;
        if failed {
            keys.append((error.str()?,))?;
        } else {
            keys.append((name, normalized(item.field("observation")?)?))?;
        }
        let b = keys.index(keys.get_item(keys.len() - 1)?)?;
        rows.push((
            a,
            b,
            text(&action, &["group", "call_id"])?,
            args.is_none(),
            failed,
        ));
    }
    Ok(detect_tool_loop(rows))
}

fn text(value: &Obj<'_>, keys: &[&'static str]) -> PyResult<String> {
    for k in keys {
        let v = value.field(k)?;
        if v.is_truthy()? {
            return v.str()?.extract();
        }
    }
    Ok(String::new())
}

fn record<'p>(
    name: &str,
    args: &Row<'p>,
    result: &Obj<'p>,
    observation: &Obj<'p>,
) -> PyResult<Row<'p>> {
    let py = args.py();
    let record = PyDict::new(py);
    let action = PyDict::new(py);
    let input = args.copy()?;
    for k in ["call_id", "goal_node_id"] {
        if input.contains(k)? {
            input.del_item(k)?;
        }
    }
    let id = text(args, &["call_id"])?;
    let group = text(result, &["request_group"])?;
    action.set_item("tool", name)?;
    action.set_item("arguments", input)?;
    action.set_item("call_id", &id)?;
    action.set_item("group", if group.is_empty() { id } else { group })?;
    let failed = result.field("success")?.is(PyBool::new(py, false))
        || matches!(result.field("status")?.string(), Some("failed" | "error"));
    record.set_item("action", action)?;
    record.set_item("observation", observation)?;
    record.set_item(
        "error",
        if failed {
            text(result, &["error_code", "error", "status"])?
        } else {
            String::new()
        },
    )?;
    Ok(record)
}

fn described(prior: &Obj<'_>, args: &Obj<'_>) -> PyResult<bool> {
    let cap = prior.field("observation")?.field("capability")?;
    if !cap.field("schema_digest")?.is_truthy()?
        || !prior
            .field("action")?
            .field("tool")?
            .eq("capability_describe")?
    {
        return Ok(false);
    }
    for k in ["tool_id", "action", "schema_digest"] {
        if !cap.field(k)?.eq(args.field(k)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn search_stalled(history: &Bound<'_, PyList>) -> PyResult<bool> {
    if history.len() < 3 {
        return Ok(false);
    }
    let last = history.len() - 1;
    for i in last - 2..=last {
        if !history
            .get_item(i)?
            .field("action")?
            .field("tool")?
            .eq("capability_search")?
        {
            return Ok(false);
        }
    }
    let mut old = std::collections::HashSet::new();
    for i in last - 2..=last {
        let obs = history.get_item(i)?.get_item("observation")?;
        if let Some(caps) = obs.get("capabilities")? {
            for spec in caps.try_iter()? {
                let digest = spec?.field("schema_digest")?;
                if let Some(key) = digest.string().filter(|s| !s.is_empty()) {
                    if i == last && !old.contains(key) {
                        return Ok(false);
                    }
                    old.insert(key.to_owned());
                }
            }
        }
    }
    Ok(true)
}

fn count(value: Obj<'_>) -> PyResult<i64> {
    if !value.is_truthy()? {
        return Ok(0);
    }
    value.py().get_type::<PyInt>().call1((value,))?.extract()
}

fn tail<'p>(value: Obj<'p>, limit: usize) -> PyResult<Bound<'p, PyList>> {
    if !value.is_truthy()? {
        return Ok(PyList::empty(value.py()));
    }
    let py = value.py();
    let list = if value.is_instance_of::<PyList>() {
        value.cast_into::<PyList>()?
    } else {
        py.get_type::<PyList>().call1((value,))?.cast_into()?
    };
    Ok(list.get_slice(list.len().saturating_sub(limit), list.len()))
}

#[pyfunction]
pub fn commit_tool_observation<'p>(
    meta: &Row<'p>,
    call: (&str, Row<'p>, Obj<'p>, Obj<'p>),
    progress: (&str, &str, bool, bool),
    receipt: Option<(&str, &str)>,
) -> PyResult<Option<Row<'p>>> {
    let (name, ref args, ref result, ref observation) = call;
    let (answers, outcome, screen, interactive) = progress;
    let py = meta.py();
    let mut stalled = count(dict_field!(meta, "tool_observation_stalled"))?;
    let mut idle = count(dict_field!(meta, "tool_no_business_progress"))?;
    let reset = meta
        .get_item("tool_observation_answers")?
        .map(|old| old.ne(answers))
        .transpose()?
        .unwrap_or(false);
    let limit = if receipt.is_some() {
        usize::MAX
    } else {
        WINDOW - 1
    };
    let mut history = tail(dict_field!(meta, "tool_observation_history"), limit)?;
    if reset {
        history = PyList::empty(py);
        meta.set_item("tool_observation_seen", PyList::empty(py))?;
        stalled = 0;
        idle = 0;
    }
    if let Some((key, digest)) = receipt {
        let observations =
            meta.call_method1("setdefault", ("tool_receipt_observations", PyDict::new(py)))?;
        if !key.is_empty() && !observations.call_method1("get", (key,))?.eq(digest)? {
            observations.set_item(key, digest)?;
            history = PyList::empty(py);
            meta.set_item("tool_observation_seen", PyList::empty(py))?;
            stalled = 0;
            if result.field("verified")?.is_true() && result.field("status")?.eq("completed")? {
                idle = 0;
            }
        }
    } else {
        history.append(record(name, args, result, observation)?)?;
        if let Some(signal) = pattern(&history)? {
            return stop(meta, history.len(), signal, None);
        }
        let mut seen = tail(dict_field!(meta, "tool_observation_seen"), usize::MAX)?;
        let fresh = !seen.contains(outcome)?;
        stalled = if fresh { 0 } else { stalled.saturating_add(1) };
        let execution = matches!(name, "execute_action" | "execute_read");
        let verified = execution
            && result.field("success")?.is_true()
            && (result.field("verified")?.is_true() || result.field("contract_checked")?.is_true())
            && result.field("status")?.eq("completed")?;
        if fresh && (verified || screen) {
            idle = 0;
        } else if (execution || matches!(name, "capability_search" | "capability_describe"))
            && !(verified
                && history.len() > 1
                && described(&history.get_item(history.len() - 2)?, args)?)
        {
            idle = idle.saturating_add(1);
        }
        if fresh {
            seen.append(outcome)?;
        }
        if seen.len() > 64 {
            seen = seen.get_slice(seen.len() - 64, seen.len());
        }
        meta.set_item("tool_observation_seen", seen)?;
    }
    meta.set_item("tool_observation_history", &history)?;
    meta.set_item("tool_observation_answers", answers)?;
    meta.set_item("tool_no_business_progress", idle)?;
    meta.set_item("tool_observation_stalled", stalled)?;
    if receipt.is_none() {
        if (interactive && search_stalled(&history)?) || idle >= 6 {
            return stop(meta, history.len(), "no_progress", Some(idle));
        }
        if stalled >= 6 {
            return stop(meta, history.len(), "no_progress", None);
        }
    }
    Ok(None)
}

fn stop<'p>(
    meta: &Row<'p>,
    len: usize,
    signal: &str,
    idle: Option<i64>,
) -> PyResult<Option<Row<'p>>> {
    if dict_field!(meta, "tool_call_limit").is_truthy()? {
        return Ok(None);
    }
    let event = PyDict::new(meta.py());
    event.set_item("reason", "tool_loop_detected")?;
    event.set_item("signal", signal)?;
    if let Some(n) = idle {
        event.set_item("consecutive_without_business_progress", n)?;
    }
    let limit = event.copy()?;
    limit.set_item("observations", len)?;
    // Count admitted calls only. A generated call_id in the rejected arguments
    // is not a reservation, nor is the stop event evidence of completion.
    if let Some(attempt) = meta.get_item("runtime_attempt")? {
        for key in ["generation", "host_attempt"] {
            limit.set_item(key, attempt.get_item(key)?)?;
        }
        let calls = dict_field!(meta, "calls");
        if calls.is_instance_of::<PyDict>() {
            limit.set_item("admissions", calls.len()?)?;
        }
    }
    limit.set_item(
        "used_tool_calls",
        meta.get_item("tool_invocation_count")?
            .unwrap_or(0i32.into_pyobject(meta.py())?.into_any()),
    )?;
    meta.set_item("tool_call_limit", limit)?;
    Ok(Some(event))
}

// Codex registry::tool_start_denial rechecks at handoff. The SQL owner charges
// once at admission; a recheck must not reject the last paid call or spend again.
#[pyfunction(signature=(meta, generation=None, charge=None))]
pub fn tool_start_denial<'p>(
    meta: &Row<'p>,
    generation: Option<Obj<'p>>,
    charge: Option<(&str, usize, Obj<'p>, Obj<'p>)>,
) -> PyResult<(&'static str, bool)> {
    use crate::context::Meter;
    const CAP: &str = "tool_call_budget_exhausted";
    const ALLOW: (&str, bool) = ("", false);
    if let Some(generation) = generation {
        let window = dict_field!(meta, "user_feedback_window");
        if window.field("generation")?.eq(generation)? && window.field("received")?.is_truthy()? {
            return Ok(("user_feedback_pending", false));
        }
    }
    let reason = dict_field!(meta, "tool_call_limit").field("reason")?;
    let stop = match reason.string() {
        Some(CAP) => CAP,
        Some("tool_loop_detected") => "tool_loop_detected",
        _ => "",
    };
    let Some((name, maximum, repair, interactive)) = charge else {
        return Ok((stop, false));
    };
    let count = match meta.get_item("tool_invocation_count")? {
        Some(value) => match value.count(0)? {
            None => return Ok(("invalid_count", false)),
            Some(n) => n,
        },
        None => {
            let calls = dict_field!(meta, "calls");
            let n = if calls.is_truthy()? { calls.len()? } else { 0 };
            n.into_pyobject(meta.py())?.into_any()
        }
    };
    let mut exhausted = count.ge(maximum)? || (repair.is_truthy()? && count.ge(repair)?);
    if !interactive.is_none() {
        let Some(limit) = interactive.field("tool_calls")?.count(1)? else {
            return Ok(("invalid_query", false));
        };
        exhausted |= count.ge(limit)?;
    }
    if name == "task_plan_read" && (exhausted || !stop.is_empty()) {
        return Ok(ALLOW);
    }
    if exhausted {
        if stop == CAP {
            return Ok((CAP, false));
        }
        let limit = PyDict::new(meta.py());
        limit.set_item("reason", CAP)?;
        limit.set_item("used_tool_calls", count)?;
        meta.set_item("tool_call_limit", limit)?;
        return Ok((CAP, true));
    }
    if !stop.is_empty() && !matches!(name, "task_evidence" | "request_input") {
        return Ok((stop, false));
    }
    meta.set_item("tool_invocation_count", count.add(1)?)?;
    Ok(ALLOW)
}
