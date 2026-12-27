//! One non-recursive walk for tool audit, registry and chat projections.
//! Compared with Codex secrets/src/sanitizer.rs. XCAGI registry substitutions
//! retain the host's exact Unicode expression and historical replacement text.
use crate::outcomes::execution_outcome;
use crate::verification::{flag, text, Row};
use pyo3::{
    exceptions::PyRecursionError,
    intern,
    prelude::*,
    types::{PyDict, PyFrozenSet, PyList, PySet, PyString},
};
use std::collections::HashSet;

type Obj<'py> = Bound<'py, PyAny>;
const PARTS: [&str; 5] = ["password", "secret", "token", "api_key", "authorization"];

enum View<'a, 'py> {
    Audit(bool),
    Public(&'a Bound<'py, PyFrozenSet>, &'a Obj<'py>),
    Registry(&'a Obj<'py>, &'a Obj<'py>),
}

impl<'py> View<'_, 'py> {
    fn project(&self, root: &Obj<'py>) -> PyResult<Obj<'py>> {
        let py = root.py();
        let mut stack = vec![];
        let mut active = HashSet::new();
        let mask = intern!(py, "***").as_any();
        let replacement = intern!(py, "[redacted]");
        // Allocate detached containers on entry, fill them in source order.
        // Remove a container from the active path on exit, so aliases are legal.
        macro_rules! shell {
            ($v:expr, $coverage:expr) => {{
                let value = $v;
                if value.is_instance_of::<PyDict>() || value.is_instance_of::<PyList>() {
                    let out = if value.is_instance_of::<PyDict>() {
                        PyDict::new(py).into_any()
                    } else {
                        PyList::empty(py).into_any()
                    };
                    stack.push((value.clone(), Some(out.clone()), $coverage));
                    out
                } else if let Ok(text) = value.cast::<PyString>() {
                    if let View::Registry(_, pattern) = self {
                        pattern
                            .call_method1(intern!(py, "sub"), (replacement, text))?
                            .into_any()
                    } else {
                        let s = text.to_string_lossy();
                        if s.chars()
                            .take(3)
                            .flat_map(char::to_lowercase)
                            .eq("sk-".chars())
                            || s.get(..7)
                                .is_some_and(|p| p.eq_ignore_ascii_case("bearer "))
                        {
                            mask.clone()
                        } else {
                            value.clone()
                        }
                    }
                } else {
                    value.clone()
                }
            }};
        }
        let result = shell!(root, false);
        while let Some((node, out, coverage)) = stack.pop() {
            let id = node.as_ptr() as usize;
            let Some(out) = out else {
                active.remove(&id);
                continue;
            };
            if !active.insert(id) {
                return Err(PyRecursionError::new_err("cyclic tool receipt"));
            }
            stack.push((node.clone(), None, false));
            if let Ok(items) = node.cast::<PyList>() {
                let dest = out.cast::<PyList>()?;
                for item in items.iter() {
                    dest.append(shell!(&item, false))?;
                }
                continue;
            }
            let source = node.cast::<PyDict>()?;
            let dest = out.cast::<PyDict>()?;
            if let View::Public(_, draft) = self {
                if let Some(proposal) = source.get_item(*draft)? {
                    if let Ok(obj) = proposal.cast::<PyDict>() {
                        if obj.contains(intern!(py, "paragraphs"))? {
                            continue;
                        }
                    }
                }
            }
            for (key, item) in source.iter() {
                let name = key.str()?;
                if matches!(self, View::Public(..) | View::Audit(true))
                    && name.to_string_lossy().starts_with('_')
                {
                    continue;
                }
                let lower = name.call_method0(intern!(py, "lower"))?;
                if let View::Registry(keys, _) = self {
                    if keys.contains(lower.call_method1(intern!(py, "replace"), ("-", "_"))?)? {
                        dest.set_item(&name, replacement)?;
                        continue;
                    }
                } else {
                    if let View::Public(private, _) = self {
                        if private.contains(&lower)?
                            || (coverage && key.eq(intern!(py, "errors"))?)
                        {
                            continue;
                        }
                    }
                    let lowered = lower.cast::<PyString>()?.to_string_lossy();
                    if PARTS.iter().any(|part| lowered.contains(part)) {
                        dest.set_item(&name, mask)?;
                        continue;
                    }
                }
                let mut hide_errors = false;
                if let View::Public(_, draft) = self {
                    if key.eq(intern!(py, "description"))? {
                        if let Ok(params) = dict_field!(source, "params").cast::<PyDict>() {
                            if params.contains(*draft)? {
                                continue;
                            }
                        }
                    }
                    if key.eq(intern!(py, "message"))?
                        && dict_field!(source, "event_type")
                            .eq(intern!(py, "runtime.model.failure"))?
                    {
                        dest.set_item(&name, intern!(py, "模型请求未完成"))?;
                        continue;
                    }
                    hide_errors =
                        key.eq(intern!(py, "goal_coverage"))? && item.is_instance_of::<PyDict>();
                }
                dest.set_item(&name, shell!(&item, hide_errors))?;
            }
        }
        Ok(result)
    }
}

#[pyfunction(signature=(value, *, omit_private=false))]
fn redact<'py>(value: &Obj<'py>, omit_private: bool) -> PyResult<Obj<'py>> {
    View::Audit(omit_private).project(value)
}
#[pyfunction]
fn project_runtime<'py>(
    value: &Obj<'py>,
    private: &Bound<'py, PyFrozenSet>,
    draft: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    View::Public(private, draft).project(value)
}
#[pyfunction]
fn project_registry<'py>(
    value: &Obj<'py>,
    keys: &Obj<'py>,
    pattern: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    View::Registry(keys, pattern).project(value)
}

/// Reject ambiguous keys at every nesting level before JSON object construction
/// discards them. Keep the caller's number parser and exact diagnostic.
#[pyfunction(signature=(pairs, message="duplicate JSON key"))]
fn unique_json_object<'py>(pairs: &Bound<'py, PyList>, message: &str) -> PyResult<Obj<'py>> {
    let obj = pairs.py().get_type::<PyDict>().call1((pairs,))?;
    if obj.len()? != pairs.len() {
        return Err(pyo3::exceptions::PyValueError::new_err(message.to_owned()));
    }
    Ok(obj)
}

/// Codex thread_history upserts a completed tool call by id. XCAGI must
/// additionally preserve the original executor's waits and uncertain effects.
#[pyfunction]
fn tool_receipt_state<'a>(
    state: &'a str,
    metadata: &Row<'_>,
    output: &Row<'_>,
    envelopes: &Obj<'_>,
    with_execution: &Obj<'_>,
) -> PyResult<(&'a str, &'static str, bool)> {
    let (wait, pending, _, reconcile) = execution_outcome(envelopes, true, false)?;
    let unknown = execution_outcome(with_execution, false, true)?.2;
    let status = dict_field!(metadata, "execution_status");
    if !unknown {
        status.hash()?;
    }
    let execution = status.extract::<&str>().unwrap_or_default();
    let success = flag(output, "success", true)?;
    let contradicted =
        success && (state == "cancelled" || (state == "failed" && execution != "succeeded"));
    let projected = match () {
        _ if unknown || state == "unknown" || contradicted => "unknown",
        _ if matches!(execution, "unknown" | "timeout") => "unknown",
        _ if state == "cancelled" => "cancelled",
        _ if matches!(wait, "approval" | "input" | "authorization") => "waiting_user",
        _ if !wait.is_empty() || pending == "blocked" => "blocked",
        _ if matches!(pending, "queued" | "pending" | "accepted") => "pending",
        _ if !pending.is_empty() => "running",
        _ if execution == "succeeded" || success => "completed",
        _ if execution == "cancelled" => "cancelled",
        _ if execution == "failed" || flag(output, "success", false)? => "failed",
        _ => state,
    };
    Ok((projected, wait, projected == "unknown" || reconcile))
}

/// A turn ending does not prove that compaction completed. Match later
/// recovery receipts by all three ids without relying on delivery order.
#[pyfunction]
fn native_compaction_counts(events: &Obj<'_>) -> PyResult<(usize, usize, usize)> {
    let py = events.py();
    let started = PySet::empty(py)?;
    let completed = PySet::empty(py)?;
    let interrupted = PySet::empty(py)?;
    for event in events.try_iter()? {
        let event = event?;
        let kind = event.getattr(intern!(py, "event_type"))?;
        let kind = match kind.extract::<&str>() {
            Ok("runtime.xiaox.item.started") => "started",
            Ok("runtime.xiaox.item.completed") => "completed",
            Ok("runtime.xiaox.turn.completed") => "turn",
            Ok("runtime.xiaox.recovery_compaction.completed") => "recovery",
            Ok(_) => continue,
            Err(_) => {
                kind.hash()?;
                continue;
            }
        };
        let data = event.getattr(intern!(py, "data"))?.cast_into::<PyDict>()?;
        if !dict_field!(&data, "protocol").eq(intern!(py, "xiaox.lifecycle.v1"))? {
            continue;
        }
        let valid = |id: &Obj<'_>| -> PyResult<bool> {
            Ok(id.is_instance_of::<PyString>()
                && id.call_method0(intern!(py, "strip"))?.is_truthy()?)
        };
        let thread = dict_field!(&data, "thread_id");
        let turn_id = dict_field!(&data, "turn_id");
        if !valid(&thread)? || !valid(&turn_id)? {
            continue;
        }
        let key = (thread, turn_id);
        if kind == "turn" {
            if text(&data, "status", "interrupted")? {
                interrupted.add(key)?;
            }
        } else if kind == "recovery" || text(&data, "item_type", "contextCompaction")? {
            let item = dict_field!(&data, "item_id");
            if valid(&item)? {
                if kind == "recovery"
                    || (kind == "completed" && text(&data, "status", "completed")?)
                {
                    completed.add((key, item))?;
                } else {
                    started.add((key, item))?;
                }
            }
        }
    }
    let mut incomplete = 0;
    let mut interrupted_count = 0;
    for item in started.iter() {
        if !completed.contains(&item)? {
            incomplete += 1;
            interrupted_count += usize::from(interrupted.contains(item.get_item(0)?)?);
        }
    }
    Ok((completed.len(), incomplete, interrupted_count))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(tool_receipt_state, m)?)?;
    m.add_function(wrap_pyfunction!(native_compaction_counts, m)?)?;
    m.add_function(wrap_pyfunction!(unique_json_object, m)?)?;
    m.add_function(wrap_pyfunction!(redact, m)?)?;
    m.add_function(wrap_pyfunction!(project_registry, m)?)?;
    m.add_function(wrap_pyfunction!(project_runtime, m)?)
}
