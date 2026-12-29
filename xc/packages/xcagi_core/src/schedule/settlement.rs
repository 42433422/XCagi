//! Codex control/completion distinguishes final status from the activity
//! notification. XCAGI also needs settled receipts and the entire pending graph.
use crate::{dimensions::RunData, outcomes::Receipt};

type Text = &'static str;
const APPROVAL: Text = "waiting_approval";
const ANSWER: Text = "waiting_user";

pub struct Terminal {
    pub state: Text,
    pub message: String,
    pub waiting: Vec<String>,
}

/// Combine all calls in this checkpoint. Never release an unexecuted
/// dependency while approval or clarification is outstanding.
pub fn terminal<E>(
    executed: &[String],
    pending: &[&str],
    mut wait: impl FnMut(&str) -> Result<Option<Text>, E>,
) -> Result<Terminal, E> {
    let (mut approval, mut answer) = (Vec::new(), Vec::new());
    for id in executed {
        match wait(id)? {
            Some(APPROVAL) => approval.push(id.clone()),
            Some(ANSWER) => answer.push(id.clone()),
            _ => {}
        }
    }
    let (state, message, mut waiting) = if !approval.is_empty() {
        (APPROVAL, "工作流等待审批".into(), approval)
    } else if !answer.is_empty() {
        (ANSWER, "工作流等待用户确认".into(), answer)
    } else if !pending.is_empty() {
        (
            "blocked",
            format!("工作流执行进入死端，未完成节点：{}", pending.join(", ")),
            answer,
        )
    } else {
        ("completed", "工作流执行完成".into(), answer)
    };
    waiting.sort_unstable();
    Ok(Terminal {
        state,
        message,
        waiting,
    })
}

/// Accept only the last receipt of each node. Reconciliation is independent
/// of the success flag and can apply to an otherwise successful host call.
#[derive(Default)]
pub struct Failure<V> {
    pub completed: Vec<V>,
    pub failed: Vec<V>,
    pub reconcile: Vec<V>,
}
pub fn failure<V: RunData>(
    latest: impl IntoIterator<Item = (V, V)>,
    mut settled: impl FnMut(&V, &V) -> Result<bool, V::Error>,
    mut reconcile: impl FnMut(&V) -> Result<bool, V::Error>,
) -> Result<Failure<V>, V::Error> {
    let mut result = Failure {
        completed: vec![],
        failed: vec![],
        reconcile: vec![],
    };
    for (id, receipt) in latest {
        let success = receipt.attr("success")?;
        let output = receipt.attr("output")?;
        if settled(&success, &output)? {
            result.completed.push(id.clone())
        }
        if !success.truthy()? {
            result.failed.push(id.clone())
        }
        if reconcile(&output)? {
            result.reconcile.push(id)
        }
    }
    Ok(result)
}

/// Old records with no explicit boolean must not advertise safe replay.
pub fn retryable<V: Receipt>(trace: &V) -> Result<Option<bool>, V::Error> {
    let evidence = trace.field("retryable")?;
    Ok(if evidence.is_true() {
        Some(true)
    } else if evidence.is_false() {
        Some(false)
    } else {
        None
    })
}

#[cfg(feature = "python")]
pub(crate) use host::register;

#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::{
        context::View,
        envelopes::python_rows,
        outcomes::Outcome,
        schedule::{routing, WorkflowSchedule},
    };
    use pyo3::{
        prelude::*,
        types::{PyDict, PyType},
    };
    use std::collections::HashSet;
    type Obj<'p> = Bound<'p, PyAny>;
    type Dict<'p> = Bound<'p, PyDict>;
    type Groups<'p> = (Vec<Obj<'p>>, Vec<Obj<'p>>, Vec<Obj<'p>>);

    #[pyfunction]
    fn workflow_failed_nodes<'p>(
        latest: &Dict<'p>,
        steps: &Bound<'p, PyType>,
    ) -> PyResult<Groups<'p>> {
        let groups = failure(
            latest.iter(),
            |ok, row| routing::settled(ok, row, steps),
            |row| {
                // Keep the ordinary result projection with read-only verdict
                // reconciliation. Pending checks may short-circuit, this must not.
                Ok(
                    Outcome::scan(python_rows(row.cast()?, steps, false), false, false)?
                        .project()
                        .3,
                )
            },
        )?;
        Ok((groups.completed, groups.failed, groups.reconcile))
    }

    #[pyfunction]
    fn workflow_settlement<'p>(
        schedule: &WorkflowSchedule,
        state: &Dict<'p>,
        executed: HashSet<String>,
        blocked: HashSet<String>,
        steps: &Bound<'p, PyType>,
    ) -> PyResult<(bool, String)> {
        let (mut skipped, pending) = schedule.unfinished(executed.clone(), blocked);
        let mut ids = Vec::from_iter(executed);
        ids.sort_unstable();
        let mut blocked = Vec::from_iter(skipped.iter().cloned());
        blocked.sort_unstable();
        state.set_item("executed", &ids)?;
        state.set_item("blocked", blocked)?;
        let outputs = state.as_any().field("node_outputs")?;
        let end = terminal(&ids, &pending, |id| -> PyResult<Option<Text>> {
            if let Ok(outputs) = outputs.cast::<PyDict>() {
                if let Some(row) = outputs.get_item(id)?.filter(View::is_object) {
                    return routing::interaction(&row, steps);
                }
            }
            Ok(None)
        })?;
        let status = PyDict::new(state.py());
        status.set_item("state", end.state)?;
        const HINT: &str = "检查计划依赖与分支结果后重新规划；不要把未执行节点报告为成功。";
        match end.state {
            "completed" => status.set_item("executed_nodes", ids)?,
            "blocked" => {
                skipped.extend(pending.iter().copied().map(String::from));
                let mut all = Vec::from_iter(skipped);
                all.sort_unstable();
                state.set_item("blocked", all)?;
                let failure = PyDict::new(state.py());
                failure.set_item("node_id", "__xcagi_schedule__")?;
                failure.set_item("error", &end.message)?;
                failure.set_item("recovery_hint", HINT)?;
                state.set_item("failure", failure)?;
                status.set_item("blocked_nodes", pending)?;
            }
            _ => {
                status.set_item("waiting_node_ids", end.waiting)?;
                status.set_item("pending_nodes", pending)?;
            }
        }
        status.set_item("message", &end.message)?;
        if end.state == "blocked" {
            status.set_item("recovery_hint", HINT)?;
        }
        state.set_item("workflow_status", status)?;
        Ok((end.state == "completed", end.message))
    }

    #[pyfunction]
    fn workflow_trace_retry<'p>(trace: &Obj<'p>) -> PyResult<(bool, Obj<'p>)> {
        let py = trace.py();
        let hint = trace
            .get("recovery_hint")?
            .unwrap_or_else(|| pyo3::types::PyString::new(py, "").into_any());
        if let Some(valid) = retryable(trace)? {
            return Ok((valid, hint));
        }
        let prefix = if hint.is_truthy()? {
            format!("{}；", hint.str()?)
        } else {
            String::new()
        };
        let message = format!(
            "{prefix}历史 trace 缺少有效的 retryable 证据，回放按不可重试展示；请先核对原执行回执"
        );
        Ok((false, message.into_pyobject(py)?.into_any()))
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(workflow_failed_nodes, m)?)?;
        m.add_function(wrap_pyfunction!(workflow_settlement, m)?)?;
        m.add_function(wrap_pyfunction!(workflow_trace_retry, m)?)
    }
}

#[test]
fn approvals_precede_input_and_unresolved_nodes_never_complete() {
    let ids = vec!["answer".to_owned(), "approval".to_owned()];
    let pending = ["write"];
    let end = terminal(&ids, &pending, |id| {
        Ok::<_, ()>(Some(if id == "answer" { ANSWER } else { APPROVAL }))
    })
    .unwrap();
    assert_eq!(end.state, APPROVAL);
    assert_eq!(end.waiting, ["approval"]);
    assert_eq!(
        terminal(&ids, &pending, |_| Ok::<_, ()>(None))
            .unwrap()
            .state,
        "blocked"
    );
    assert_eq!(
        retryable(&&serde_json::json!({"retryable":1})).unwrap(),
        None
    );
}
