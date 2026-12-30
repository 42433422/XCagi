//! Codex agent/control/{interrupt,resume}.rs checks target identity before
//! interrupting and rejects cycles in persisted ancestry. XCAGI additionally
//! fences the original command and lets the host CAS every durable projection.
use super::CancelPath;
use crate::{
    context::Meter,
    dimensions::RunData,
    outcomes::Receipt,
    plan::{required, Record},
    surface::Source,
};

/// Evaluate under the repository run fence, before superseding any command.
/// A requested cancellation can be replaced until the run itself is cancelled.
pub fn command_conflict<V: RunData>(
    run: &V,
    action: &str,
) -> Result<Option<&'static str>, V::Error> {
    if run.is_null() {
        return Ok(None);
    }
    let status = run.attr("status")?;
    if action == "pause" && status.equals("cancelled")? {
        return Ok(Some("任务已结束，迟到的暂停命令不能覆盖原控制回执"));
    }
    if action == "resume" && status.equals("queued")? {
        let meta = run.attr("metadata")?;
        let pending = meta.field("_xiaox_queued_request")?;
        if meta.field("runtime_type")?.equals("xiaox")?
            && pending.is_object()
            && pending.field("state")?.equals("queued")?
        {
            return Ok(Some("原任务已在排队，不能覆盖原控制回执"));
        }
    }
    Ok(None)
}

pub fn active_control<V: Record + Receipt>(command: &V) -> Result<bool, V::Error> {
    if command.is_null() {
        return Ok(false);
    }
    let status = required!(command, "status");
    status.hash_check()?;
    if !matches!(status.string(), Some("requested" | "applied")) {
        return Ok(false);
    }
    let action = required!(command, "action");
    action.hash_check()?;
    Ok(matches!(action.string(), Some("pause" | "cancel")))
}

fn projected<V: RunData>(run: &V, command: &V) -> Result<bool, V::Error> {
    if run.is_null() {
        return Ok(false);
    }
    let target = if required!(command, "action").equals("cancel")? {
        "cancelled"
    } else {
        "paused"
    };
    let control = required!(run, "metadata").field("control")?;
    Ok(required!(run, "status").equals(target)?
        && control.field("state")?.equals(target)?
        && control
            .field("command_id")?
            .same(&required!(command, "command_id"))?)
}

pub(super) fn terminal<V: Receipt>(status: &V) -> Result<bool, V::Error> {
    status.hash_check()?;
    Ok(status
        .string()
        .is_some_and(|s| s == "completed" || crate::task::TERMINAL.contains(&s)))
}

/// Only the worker holding uncommitted facts can flush them. Replays of an
/// already applied command must never save an old worker snapshot.
pub fn command_phase<V: RunData>(run: &V, command: &V) -> Result<&'static str, V::Error> {
    if !active_control(command)? {
        return Ok("ignore");
    }
    if command.attr("status")?.equals("applied")? {
        return Ok(if projected(run, command)? {
            "observed"
        } else {
            "rebase"
        });
    }
    Ok(if terminal(&run.attr("status")?)? {
        "rebase"
    } else {
        "flush"
    })
}

/// Pause is acknowledged atomically with its projection. Cancel also has
/// child propagation and queue state to settle after the run write.
pub fn command_result<V: RunData>(
    run: &V,
    command: &V,
) -> Result<(Option<&'static str>, bool), V::Error> {
    let applied = projected(run, command)?;
    let cancel = command.attr("action")?.equals("cancel")?;
    let mark = command.attr("status")?.equals("requested")? && (!applied || cancel);
    Ok((
        mark.then_some(if applied { "applied" } else { "rejected" }),
        applied && cancel,
    ))
}

/// Empty means a verified complete cursor. Invalid paths must not restart
/// at the root or skip siblings. Every saved parent points to the next frame.
pub fn restore_cancel<V: Source + Meter>(
    root: &str,
    saved: &V,
    depth: usize,
) -> Result<Option<CancelPath>, V::Error> {
    if saved.is_null() {
        return Ok(Some(vec![(root.to_owned(), String::new())]));
    }
    if !saved.is_object() || saved.field("version")?.bounded(1) != Some(1) {
        return Ok(None);
    }
    let rows = saved.field("stack")?;
    let Some(frames) = rows.list() else {
        return Ok(None);
    };
    if frames.len() > depth
        || !saved.field("state")?.equals(if frames.len() == 0 {
            "complete"
        } else {
            "pending"
        })?
    {
        return Ok(None);
    }
    let mut stack: CancelPath = Vec::with_capacity(frames.len());
    for row in frames {
        if !row.is_object() || row.observed_size()? != 2 {
            return Ok(None);
        }
        let (id, after) = (row.field("run_id")?, row.field("after")?);
        let (Some(id), Some(after)) = (id.string(), after.string()) else {
            return Ok(None);
        };
        if id.is_empty()
            || id != stack.last().map_or(root, |(_, cursor)| cursor.as_str())
            || stack.iter().any(|(seen, _)| seen == id)
        {
            return Ok(None);
        }
        stack.push((id.into(), after.into()));
    }
    Ok(Some(stack))
}

pub fn retryable_run<V: Receipt>(status: &V) -> Result<bool, V::Error> {
    status.hash_check()?;
    Ok(matches!(status.string(), Some("failed" | "blocked")))
}

pub(crate) const UNSETTLED: &str = "任务执行结果尚需人工核对，不能恢复执行";

/// Resume is a no-op outside pause. Explicit retries must check outstanding
/// receipts even on terminal runs, before deciding whether work can restart.
pub fn restart<V: RunData>(
    run: &V,
    retry: bool,
    blocked: impl FnOnce() -> Result<bool, V::Error>,
) -> Result<Result<bool, &'static str>, V::Error> {
    let status = run.attr("status")?;
    if !retry && !status.equals("paused")? {
        return Ok(Ok(false));
    }
    if blocked()? {
        return Ok(Err(UNSETTLED));
    }
    if retry && status.equals("cancelled")? {
        return Ok(Err("已取消任务不能自动重做，请明确发起新的业务任务"));
    }
    Ok(Ok(!retry || retryable_run(&status)?))
}

/// Codex agent/control/resume.rs restores parent ownership before admitting
/// a child. Only an authenticated parent's task alias can stand in for a session.
pub fn history_lookup<V: RunData>(
    run: &V,
    context: &V,
    plan: &V,
    (alias, session): (&str, bool),
    parent: impl FnOnce(V) -> Result<Option<(V, V)>, V::Error>,
    cron: impl FnOnce() -> Result<bool, V::Error>,
    same_task: impl Fn(V, Option<V>) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    const REV: &str = "_conversation_revision";
    let meta = run.attr("metadata")?;
    let original = meta.field("runtime_context")?;
    let nodes = if plan.is_null() {
        plan.null()
    } else {
        plan.attr("nodes")?
    };
    let history = nodes.any(|n| n.attr("tool_id")?.equals("conversation_history"))?
        || context.marked("history")?
        || original.marked("history")?
        || meta.marked("_xiaox_history")?;
    let task_plan = |p: &V, m: &V, workspace| -> Result<bool, V::Error> {
        Ok(!p.is_null()
            && p.attr("metadata")?
                .field("source")?
                .equals("unified_task_api")?
            && m.marked("task_request")?
            && same_task(m.field("task_context")?, workspace)?)
    };
    let workspace = context.field("workspace_id")?;
    let task = task_plan(plan, &meta, Some(workspace.clone()))?;
    if history || context.get(REV)?.is_some() {
        return Ok(true);
    }
    if !session && !plan.is_null() {
        if task {
            return Ok(false);
        }
        let id = original.field("parent_run_id")?;
        if run
            .attr("plan_id")?
            .string()
            .is_some_and(|s| s.starts_with("emp-collab-"))
            && original.yes("employee_collaboration_run")?
            && id.truthy()?
            && workspace.matches_id(alias)?
            && !nodes.any(|n| {
                Ok(!n.attr("tool_id")?.equals("employee")?
                    || !n.attr("action")?.equals("context")?)
            })?
        {
            if let Some((owner, graph)) = parent(id)? {
                let saved = owner.field("runtime_context")?;
                if task_plan(&graph, &owner, None)?
                    && saved.field("workspace_id")?.matches_id(alias)?
                    && !saved.marked("session_id")?
                    && !saved.marked("history")?
                    && saved.get(REV)?.is_none()
                {
                    return Ok(false);
                }
            }
        }
    }
    if original.get(REV)?.is_none() && cron()? {
        return Ok(false);
    }
    Ok(meta.marked("checkpoint")?
        || meta.marked("recovery")?
        || meta.marked("control")?
        || run
            .attr("steps")?
            .any(|s| s.attr("status")?.equals("completed"))?)
}

/// Only interrupted work is reopened. Completed steps retain their receipt,
/// while interrupted tool calls must be closed rather than replayed in place.
pub fn rewind<V: RunData>(
    run: &V,
    mut reset: impl FnMut(V) -> Result<(), V::Error>,
    mut expire: impl FnMut(V) -> Result<(), V::Error>,
) -> Result<Vec<V>, V::Error> {
    let mut completed = vec![];
    for step in run.attr("steps")?.entries()? {
        let step = step?;
        let status = step.attr("status")?;
        status.hash_check()?;
        match status.string() {
            Some("running" | "failed") => reset(step)?,
            Some("completed") => completed.push(step.attr("step_id")?),
            _ => {}
        }
    }
    for call in run.attr("tool_calls")?.entries()? {
        let call = call?;
        if call.attr("status")?.equals("running")? {
            expire(call)?
        }
    }
    Ok(completed)
}

#[cfg(feature = "python")]
pub(super) fn register(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    use crate::{context::View, dimensions::control, memory_graph::object};
    use pyo3::{intern, prelude::*, types::PyDict};
    type Obj<'py> = Bound<'py, PyAny>;

    // Codex tasks/mod.rs closes the active turn before publishing TurnAborted.
    // Reconciliation must see skipped work and any unconfirmed employee call.
    #[pyfunction]
    fn project_run_control(
        run: &Obj<'_>,
        cancel: bool,
        channel: &str,
        requested_by: &Obj<'_>,
        command_id: &Obj<'_>,
        reconcile: &Obj<'_>,
    ) -> PyResult<()> {
        let py = run.py();
        let meta = run.getattr("metadata")?;
        let (resume, fence, recovery, skipped, completed) = control(run, cancel, channel)?;
        if fence {
            meta.set_item("non_retryable", true)?;
        }
        if let Some(code) = recovery {
            let previous = meta.field("recovery")?;
            let next = PyDict::new(py);
            if previous.is_truthy()? {
                next.update(previous.cast()?)?;
            }
            next.set_item("state", "manual_reconciliation_required")?;
            next.set_item("error_code", code)?;
            meta.set_item("recovery", next)?;
        }
        for step in skipped {
            step.setattr("status", "skipped")?;
            step.setattr("error", "run cancelled before execution")?;
        }
        let (state, event, message) = if cancel {
            ("cancelled", "run.cancelled", "Agent run 已取消")
        } else {
            ("paused", "run.paused", "Agent run 已暂停")
        };
        run.setattr("status", state)?;
        if cancel {
            let error = if reconcile.call1((run,))?.is_truthy()? {
                "任务已停止继续执行；已有调用结果仍需人工核对"
            } else {
                "run cancelled"
            };
            run.setattr("error", error)?;
        }
        let receipt = object!(py; state: state, requested_by: requested_by, command_id: command_id);
        if let Some(status) = resume {
            receipt.set_item("resume_status", status)?;
        }
        meta.set_item("control", receipt)?;
        if cancel {
            let previous = run.getattr("final_output")?;
            let output = PyDict::new(py);
            if previous.is_truthy()? {
                output.call_method1("update", (previous,))?;
            }
            output.set_item("cancelled", true)?;
            output.set_item("completed_step_ids", completed)?;
            run.setattr("final_output", output)?;
        }
        for row in run.getattr("events")?.try_iter()? {
            if row?.getattr("event_type")?.eq(event)? {
                return Ok(());
            }
        }
        // AgentRun.add_event owns trace_id and task_id.
        let data = object!(py; requested_by: requested_by);
        if cancel {
            let context = meta.field("runtime_context")?;
            let tenant = if context.is_truthy()? {
                context.call_method1("get", ("tenant_id",))?
            } else {
                context
            };
            data.set_item("execution_status", state)?;
            if tenant.is_truthy()? {
                data.set_item("tenant_id", tenant.str()?)?;
            } else {
                data.set_item("tenant_id", "")?;
            }
        }
        run.call_method1("add_event", (event, message, data))?;
        Ok(())
    }
    native_functions!(m; project_run_control)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn commands_respect_original_control_receipts() {
        let mut run = json!({"status":"running","metadata":{"runtime_type":"xiaox","_xiaox_queued_request":{"state":"queued"}}});
        assert_eq!(command_conflict(&&run, "pause").unwrap(), None);
        run["status"] = json!("cancelled");
        assert!(command_conflict(&&run, "pause").unwrap().is_some());
        assert_eq!(command_conflict(&&run, "cancel").unwrap(), None);
        run["status"] = json!("queued");
        assert!(command_conflict(&&run, "resume").unwrap().is_some());
        run["metadata"]["runtime_type"] = json!("other");
        assert_eq!(command_conflict(&&run, "resume").unwrap(), None);
    }

    #[test]
    fn resume_does_not_reopen_terminal_or_unsettled_work() {
        let cancelled = json!({"status":"cancelled"});
        assert!(!restart(&&cancelled, false, || unreachable!())
            .unwrap()
            .unwrap());
        assert!(restart(&&cancelled, true, || Ok(false)).unwrap().is_err());
        for status in ["failed", "blocked"] {
            let run = json!({"status":status});
            assert!(restart(&&run, true, || Ok(true)).unwrap().is_err());
            assert!(restart(&&run, true, || Ok(false)).unwrap().unwrap());
        }
    }

    #[test]
    fn reject_cycles_and_unrelated_resume_paths() {
        let mut saved = json!({"version":1,"state":"pending","stack":[{"run_id":"r","after":"a"},{"run_id":"a","after":""}]});
        let valid = |s: &serde_json::Value| restore_cancel("r", &s, 64).unwrap().is_some();
        assert!(valid(&saved));
        saved["stack"][0]["after"] = json!("b");
        assert!(!valid(&saved));
        saved["stack"][0]["after"] = json!("r");
        saved["stack"][1]["run_id"] = json!("r");
        assert!(!valid(&saved));
        saved["stack"] = json!([]);
        assert!(!valid(&saved));
        saved["state"] = json!("complete");
        assert!(valid(&saved));
    }
    #[test]
    fn control_receipts_are_bound_to_original_command() {
        let run = json!({"status":"cancelled","metadata":{"control":{"command_id":"x","state":"cancelled"}}});
        let mut cmd = json!({"action":"cancel","status":"requested","command_id":"y"});
        assert_eq!(command_phase(&&run, &&cmd).unwrap(), "rebase");
        assert_eq!(
            command_result(&&run, &&cmd).unwrap(),
            (Some("rejected"), false)
        );
        cmd["command_id"] = json!("x");
        assert_eq!(
            command_result(&&run, &&cmd).unwrap(),
            (Some("applied"), true)
        );
        cmd["status"] = json!("applied");
        assert_eq!(command_phase(&&run, &&cmd).unwrap(), "observed");
    }
}
