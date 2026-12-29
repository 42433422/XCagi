//! Codex spawn pins the caller and parent turn. For each SQL ancestor, require
//! the recorded business call and intersect grants without expanding pack scope.
use crate::context::View;
use pyo3::{prelude::*, types::PyDict};
use std::collections::BTreeSet;
type Value<'py> = Bound<'py, PyAny>;
type Grant = Option<BTreeSet<String>>;
type Scope = Option<Vec<String>>;
type Edge<'py> = (Value<'py>, Value<'py>, Value<'py>);

#[pyfunction(signature=(actions, ancestors, fields, digest, error))]
pub(super) fn hierarchy_authority(
    actions: Option<Vec<String>>,
    ancestors: &Value<'_>,
    fields: &Value<'_>,
    digest: &Value<'_>,
    error: &Value<'_>,
) -> PyResult<(Scope, Scope)> {
    let mut allowed: Grant = actions.map(|v| v.into_iter().collect());
    let mut selected: Grant = None;
    let deny = |reason: &str| {
        error
            .call1(("hierarchy_authority_changed", reason))
            .map(PyErr::from_value)
    };
    for edge in ancestors.try_iter()? {
        let (child, parent, runtime): Edge<'_> = edge?.extract()?;
        let meta = child.getattr("metadata")?;
        let plan = parent.getattr("metadata")?.field("runtime_hierarchy")?;
        let task = meta.field("task_context")?.field("task_id")?;
        let nodes = meta.field("plan")?.field("nodes")?;
        let steps = child.getattr("steps")?;
        let id = child.getattr("run_id")?;
        let mut first: Option<Value<'_>> = None;
        let changed = "原层级业务授权关联已改变";
        let missing = "原层级业务调用关联缺失";
        let calls = runtime.field("calls")?;
        let Ok(rows) = calls.cast::<PyDict>() else {
            return Err(deny(missing)?);
        };
        for (_, call) in rows.iter() {
            if call.field("child_run_id")?.ne(&id)? {
                continue;
            }
            if let Some(original) = &first {
                for key in [
                    "goal_node_id",
                    "child_task_id",
                    "fingerprint",
                    "narrowed_allowed_actions",
                    "context_keys",
                    "tool_id",
                    "action",
                ] {
                    if call.field(key)?.ne(original.field(key)?)? {
                        return Err(deny(changed)?);
                    }
                }
            } else {
                first = Some(call);
            }
        }
        let Some(call) = first else {
            return Err(deny(missing)?);
        };
        if !nodes.is_list() || nodes.len()? != 1 || steps.len()? != 1 {
            return Err(deny(missing)?);
        }
        let node = nodes.get_item(0)?;
        let step = steps.get_item(0)?;
        let goal = plan
            .field("nodes")?
            .call_method1("get", (call.field("goal_node_id")?,))?;
        let capability = goal.field("capability")?;
        if plan.field("owner_run_id")?.ne(parent.getattr("run_id")?)?
            || !task.is_truthy()?
            || call.field("child_task_id")?.ne(task)?
            || goal.field("kind")?.ne("atomic")?
            || goal
                .field("allowed_actions")?
                .ne(call.field("narrowed_allowed_actions")?)?
            || goal
                .field("context_keys")?
                .ne(call.field("context_keys")?)?
            || node.field("node_id")?.ne(step.getattr("node_id")?)?
        {
            return Err(deny(changed)?);
        }
        let payload = PyDict::new(child.py());
        for key in ["tool_id", "action", "params"] {
            let value = node.field(key)?;
            if value.ne(step.getattr(key)?)?
                || (key != "params"
                    && (value.ne(call.field(key)?)? || value.ne(capability.field(key)?)?))
            {
                return Err(deny(changed)?);
            }
            payload.set_item(key, value)?;
        }
        if digest.call1((payload,))?.ne(call.field("fingerprint")?)? {
            return Err(deny(changed)?);
        }
        for (key, grant, reason) in [
            (
                "narrowed_allowed_actions",
                &mut allowed,
                "原层级能力范围无效",
            ),
            ("context_keys", &mut selected, "原层级上下文范围无效"),
        ] {
            let frozen = call.field(key)?;
            if frozen.is_none() {
                continue;
            }
            let Some(values) = frozen.list() else {
                return Err(deny(reason)?);
            };
            let mut subset = BTreeSet::new();
            for value in values {
                let Some(text) = value.string() else {
                    return Err(deny(reason)?);
                };
                if key == "context_keys" && !fields.contains(text)? {
                    return Err(deny(reason)?);
                }
                if grant.as_ref().is_none_or(|prior| prior.contains(text)) {
                    subset.insert(text.to_owned());
                }
            }
            *grant = Some(subset);
        }
    }
    let sorted = |grant: Grant| grant.map(|values| values.into_iter().collect());
    Ok((sorted(allowed), sorted(selected)))
}
