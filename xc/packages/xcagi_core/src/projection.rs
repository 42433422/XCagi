//! Shared public visibility rules. Neither projection mutates the input.
//! Compared with Codex secrets/src/sanitizer.rs. XCAGI registry substitutions
//! retain the host's exact Unicode expression and historical replacement text.
use crate::{
    context::{Meter, View as Data},
    outcomes::{execution_facts, Receipt},
    plan::Record,
};
use serde_json::Value;
use std::collections::HashSet;
type Text = &'static str;
type Totals = (usize, usize, usize);

pub fn receipt_state<'a>(
    state: &'a str,
    metadata: &Value,
    output: &Value,
) -> (&'a str, Text, bool) {
    receipt(
        state,
        &metadata,
        &output,
        execution_facts(output, false),
        execution_facts(output, true).2,
    )
    .unwrap()
}

fn receipt<'a, V: Receipt>(
    state: &'a str,
    metadata: &V,
    output: &V,
    (wait, pending, _, reconcile): (Text, Text, bool, bool),
    unknown: bool,
) -> Result<(&'a str, Text, bool), V::Error> {
    let status = metadata.field("execution_status")?;
    if !unknown {
        status.hash_check()?;
    }
    let execution = status.string().unwrap_or_default();
    let success = output.yes("success")?;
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
        _ if execution == "failed" || output.no("success")? => "failed",
        _ => state,
    };
    Ok((projected, wait, projected == "unknown" || reconcile))
}

/// Match the thread, turn and original item, regardless of delivery order.
enum Compaction<V> {
    Interrupted((V, V)),
    Item((V, V), V, bool),
}

fn compaction<V: Record + Receipt + Meter>(event: V) -> Result<Option<Compaction<V>>, V::Error> {
    let Some(kind) = event.attribute("event_type")? else {
        return Ok(None);
    };
    let kind = match kind.string() {
        Some("runtime.xiaox.item.started") => "started",
        Some("runtime.xiaox.item.completed") => "completed",
        Some("runtime.xiaox.turn.completed") => "turn",
        Some("runtime.xiaox.recovery_compaction.completed") => "recovery",
        Some(_) => return Ok(None),
        None => {
            kind.hash_check()?;
            return Ok(None);
        }
    };
    let Some(data) = event.attribute("data")? else {
        return Ok(None);
    };
    if !data.dictionary()? || !data.field("protocol")?.equals(crate::lifecycle::PROTOCOL)? {
        return Ok(None);
    }
    let key = (data.field("thread_id")?, data.field("turn_id")?);
    if !key.0.nonblank()? || !key.1.nonblank()? {
        return Ok(None);
    }

    if kind == "turn" {
        return Ok((data.field("status")?.string() == Some("interrupted"))
            .then_some(Compaction::Interrupted(key)));
    }
    if kind != "recovery" && data.field("item_type")?.string() != Some("contextCompaction") {
        return Ok(None);
    }
    let item = data.field("item_id")?;
    if !item.nonblank()? {
        return Ok(None);
    }
    let done = kind == "recovery"
        || (kind == "completed" && data.field("status")?.string() == Some("completed"));
    Ok(Some(Compaction::Item(key, item, done)))
}

pub fn compaction_counts(events: &[Value]) -> Totals {
    let (mut started, mut completed, mut interrupted) =
        (HashSet::new(), HashSet::new(), HashSet::new());
    for event in events {
        match compaction(event).unwrap() {
            Some(Compaction::Interrupted(key)) => {
                interrupted.insert(key);
            }
            Some(Compaction::Item(key, id, done)) => {
                (if done { &mut completed } else { &mut started }).insert((key, id));
            }
            None => {}
        }
    }
    let mut totals = (completed.len(), 0, 0);
    for (key, _) in started.difference(&completed) {
        totals.1 += 1;
        totals.2 += usize::from(interrupted.contains(key));
    }
    totals
}

const MASK: Text = "***";
const FAILURE: Text = "模型请求未完成";
fn secret(s: &str) -> bool {
    ["password", "secret", "token", "api_key", "authorization"]
        .iter()
        .any(|part| s.contains(part))
}

fn masked(s: &str) -> bool {
    s.chars()
        .take(3)
        .flat_map(char::to_lowercase)
        .eq("sk-".chars())
        || s.get(..7)
            .is_some_and(|p| p.eq_ignore_ascii_case("bearer "))
}

enum Field {
    Hide,
    Mask,
    Failure,
    Copy(bool),
}

/// Private names and coverage diagnostics disappear before substring masking.
/// Compare the original key, not its string representation, for reserved fields.
#[inline(always)]
fn public_field<V: Data>(
    row: &V,
    coverage: bool,
    key: impl Fn(Text) -> Result<bool, V::Error>,
    secret_key: impl FnOnce() -> Result<bool, V::Error>,
    has_draft: impl FnOnce(V) -> Result<bool, V::Error>,
) -> Result<Field, V::Error> {
    if coverage && key("errors")? {
        return Ok(Field::Hide);
    }
    if secret_key()? {
        return Ok(Field::Mask);
    }
    if key("description")? && has_draft(row.field("params")?)? {
        return Ok(Field::Hide);
    }
    if key("message")? && row.field("event_type")?.equals("runtime.model.failure")? {
        return Ok(Field::Failure);
    }
    Ok(Field::Copy(key("goal_coverage")?))
}

/// Borrow the original JSON, staging destinations before following children.
/// Only retained fields receive storage, in their original insertion order.
pub fn project_runtime(root: &Value, private: &HashSet<String>, draft: &str) -> Value {
    let mut result = Value::Null;
    let mut stack = vec![(root, &mut result, false)];
    while let Some((source, dest, coverage)) = stack.pop() {
        match source {
            Value::Object(map) => {
                let mut output = serde_json::Map::new();
                let mut children = Vec::new();
                if source
                    .get(draft)
                    .is_none_or(|v| v.get("paragraphs").is_none())
                {
                    for (name, value) in map {
                        if name.starts_with('_') {
                            continue;
                        }
                        let lower = name.to_lowercase();
                        if private.contains(&lower) {
                            continue;
                        }
                        let action = public_field(
                            &source,
                            coverage,
                            |key| Ok(name == key),
                            || Ok(secret(&lower)),
                            |params| Ok(params.get(draft).is_some()),
                        )
                        .unwrap();
                        let (out, follow) = match action {
                            Field::Hide => continue,
                            Field::Mask => (Value::from(MASK), None),
                            Field::Failure => (Value::from(FAILURE), None),
                            Field::Copy(nested) => (Value::Null, Some((value, nested))),
                        };
                        output.insert(name.clone(), out);
                        children.push(follow);
                    }
                }
                *dest = Value::Object(output);
                for (item, slot) in children
                    .into_iter()
                    .zip(dest.as_object_mut().unwrap().values_mut())
                {
                    if let Some((value, nested)) = item {
                        stack.push((value, slot, nested));
                    }
                }
            }
            Value::Array(items) => {
                *dest = Value::Array(vec![Value::Null; items.len()]);
                for (v, slot) in items.iter().zip(dest.as_array_mut().unwrap()) {
                    stack.push((v, slot, false));
                }
            }
            Value::String(text) if masked(text) => *dest = Value::from(MASK),
            scalar => *dest = scalar.clone(),
        }
    }
    result
}

#[cfg(feature = "python")]
mod artifacts;
#[cfg(feature = "python")]
mod calls;
#[cfg(feature = "python")]
mod events;
#[cfg(feature = "python")]
mod usage;
#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{compaction, masked, public_field, secret, Compaction, Field, FAILURE, MASK};
    use crate::outcomes::execution_outcome;
    use crate::verification::Row;
    use pyo3::{
        exceptions::PyRecursionError,
        intern,
        prelude::*,
        types::{PyDict, PyFrozenSet, PyList, PySet, PyString},
    };
    use std::collections::HashSet;

    type Obj<'py> = Bound<'py, PyAny>;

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
            let mask = intern!(py, MASK).as_any();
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
                        } else if masked(&text.to_string_lossy()) {
                            mask.clone()
                        } else {
                            value.clone()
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
                    let sensitive =
                        || Ok::<_, PyErr>(secret(&lower.cast::<PyString>()?.to_string_lossy()));
                    let action = match self {
                        View::Registry(keys, _) => {
                            if keys
                                .contains(lower.call_method1(intern!(py, "replace"), ("-", "_"))?)?
                            {
                                dest.set_item(&name, replacement)?;
                                continue;
                            }
                            Field::Copy(false)
                        }
                        View::Audit(_) if sensitive()? => Field::Mask,
                        View::Audit(_) => Field::Copy(false),
                        View::Public(private, _) if private.contains(&lower)? => Field::Hide,
                        View::Public(_, draft) => public_field(
                            source.as_any(),
                            coverage,
                            |k| super::Data::equals(&key, k),
                            sensitive,
                            |params| match params.cast::<PyDict>() {
                                Ok(p) => p.contains(*draft),
                                Err(_) => Ok(false),
                            },
                        )?,
                    };
                    match action {
                        Field::Hide => continue,
                        Field::Mask => dest.set_item(&name, mask)?,
                        Field::Failure => dest.set_item(&name, intern!(py, FAILURE))?,
                        Field::Copy(hide) => dest.set_item(&name, shell!(&item, hide))?,
                    }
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
        super::receipt(
            state,
            metadata.as_any(),
            output.as_any(),
            execution_outcome(envelopes, true, false)?,
            execution_outcome(with_execution, false, true)?.2,
        )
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
            match compaction(event?)? {
                Some(Compaction::Interrupted(key)) => interrupted.add(key)?,
                Some(Compaction::Item(key, id, done)) => {
                    (if done { &completed } else { &started }).add((key, id))?
                }
                None => {}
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
        super::artifacts::register(m)?;
        super::calls::register(m)?;
        super::events::register(m)?;
        super::usage::register(m)?;
        m.add_function(wrap_pyfunction!(tool_receipt_state, m)?)?;
        m.add_function(wrap_pyfunction!(native_compaction_counts, m)?)?;
        m.add_function(wrap_pyfunction!(unique_json_object, m)?)?;
        m.add_function(wrap_pyfunction!(redact, m)?)?;
        m.add_function(wrap_pyfunction!(project_registry, m)?)?;
        m.add_function(wrap_pyfunction!(project_runtime, m)?)
    }
}

#[test]
fn hide_private_data_before_publication() {
    use serde_json::json;
    let raw = json!({"hidden":"secret", "api_token":"raw","a":[{"draft":{"paragraphs":[]}}, "Bearer secret"],
      "goal_coverage":{"errors":["private"],"covered":true},"event_type":"runtime.model.failure","message":"private"});
    let view = project_runtime(&raw, &HashSet::from(["hidden".to_owned()]), "draft");
    assert_eq!(
        view,
        json!({"api_token":"***","a":[{},"***"],"goal_coverage":{"covered":true},"event_type":"runtime.model.failure","message":"模型请求未完成"})
    );
    assert_eq!(raw["api_token"], "raw");
    assert_eq!(
        receipt_state("failed", &json!({}), &json!({"success":true})).0,
        "unknown"
    );
}

#[test]
fn recovery_is_scoped_to_the_original_item() {
    use serde_json::json;
    let event = |kind: &str, id: &str| {
        json!({"event_type":format!("runtime.xiaox.{kind}"),"data":{
        "thread_id":"t","turn_id":"1","item_id":id,"protocol":"xiaox.lifecycle.v1",
        "item_type":"contextCompaction","status":"interrupted"}})
    };
    let mut events = [
        event("recovery_compaction.completed", "b"),
        event("turn.completed", "a"),
        event("item.started", "a"),
    ];
    assert_eq!(compaction_counts(&events), (1, 1, 1));
    events[0] = event("recovery_compaction.completed", "a");
    assert_eq!(compaction_counts(&events), (1, 0, 0));
}
