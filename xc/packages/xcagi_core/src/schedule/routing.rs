//! A finished call can release successors only after its effects settle.
//! Preserve missing route evidence separately from an explicit rejection.
use super::*;
use crate::context::View;

pub fn halted<V: View>(state: &V) -> Result<bool, V::Error> {
    let failure = state.field("failure")?;
    Ok(failure.truthy()?
        && (failure.field("halt")?.truthy()? || !failure.field("isolated")?.truthy()?))
}

pub type Next<'a> = (Option<&'a str>, Vec<&'a str>, bool);

impl WorkflowSchedule {
    pub fn advance<E>(
        &self,
        done: HashSet<String>,
        blocked: HashSet<String>,
        mut receipt: impl FnMut(&str, bool) -> Result<Decision, E>,
    ) -> Result<Option<Next<'_>>, E> {
        let mut selected = HashMap::new();
        for id in &done {
            match receipt(id, !blocked.contains(id))? {
                Decision::Hold => return Ok(None),
                Decision::Pass => (),
                Decision::Selected(target) => {
                    selected.insert(id.clone(), target);
                }
            }
        }
        Ok(Some(self.ready(done, blocked, selected)))
    }
}
#[derive(Clone)]
pub enum Decision {
    Hold,
    Pass,
    Selected(Option<String>),
}

#[cfg(feature = "python")]
pub(crate) use host::{interaction, register, settled};
#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::{
        envelopes::python_rows,
        outcomes::{workflow_wait, Outcome},
    };
    use crate::{memory_graph::object, runtime_receipts::attr};
    use pyo3::{
        intern,
        types::{PyDict, PyType},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    type Steps<'p> = Bound<'p, PyType>;

    pub(crate) fn interaction<'p>(
        output: &Obj<'p>,
        steps: &Steps<'p>,
    ) -> PyResult<Option<&'static str>> {
        workflow_wait(python_rows(output.cast()?, steps, true))
    }

    #[pyfunction(name = "workflow_settled")]
    pub(crate) fn settled<'p>(
        success: &Obj<'p>,
        output: &Obj<'p>,
        steps: &Steps<'p>,
    ) -> PyResult<bool> {
        Ok(success.is_true()
            && Outcome::scan(python_rows(output.cast()?, steps, false), true, true)?
                .project()
                .1
                .is_empty()
            && interaction(output, steps)?.is_none())
    }

    #[pyfunction]
    fn workflow_branch<'p>(node: &Obj<'p>, output: &Obj<'p>) -> PyResult<Option<String>> {
        let branches = node.getattr("branches")?;
        if branches.is_truthy()? {
            for b in branches.try_iter()? {
                let b = b?;
                let cond = b.getattr("condition")?;
                let key = cond.field("key")?;
                if !key.is_string() {
                    continue;
                }
                let actual = match output.cast::<PyDict>() {
                    Ok(row) => row.get_item(key)?.unwrap_or_else(|| output.null()),
                    Err(_) => output.null(),
                };
                let expected = match cond.get("equals")? {
                    Some(v) => v,
                    None => cond.field("value")?,
                };
                if actual.eq(expected)? {
                    return Ok(Some(b.getattr("target")?.str()?.to_string()));
                }
            }
        }
        Ok(None)
    }

    fn lookup<'p>(outputs: &Obj<'p>, id: &str) -> PyResult<Option<Obj<'p>>> {
        if !outputs.truthy()? {
            return Ok(None);
        }
        Ok(outputs
            .cast::<PyDict>()?
            .get_item(id)?
            .filter(View::is_object))
    }

    #[pyfunction]
    fn workflow_release<'p>(state: &Obj<'p>, id: &str, steps: &Steps<'p>) -> PyResult<bool> {
        if halted(state)? {
            return Ok(false);
        }
        let blocked = state.field("blocked")?;
        if blocked.truthy()? && blocked.contains(id)? {
            return Ok(false);
        }
        match lookup(&state.field("node_outputs")?, id)? {
            None => Ok(false),
            Some(out) => settled(&out.field("success")?, &out, steps),
        }
    }

    fn node_ids(state: &Obj<'_>, key: &'static str) -> PyResult<HashSet<String>> {
        let value = state.field(key)?;
        if !value.truthy()? {
            return Ok(HashSet::new());
        }
        value.try_iter()?.map(|v| v?.extract()).collect()
    }

    #[pyfunction]
    fn workflow_advance<'s, 'p>(
        schedule: &'s WorkflowSchedule,
        state: &Obj<'p>,
        nodes: &Bound<'p, PyDict>,
        steps: &Steps<'p>,
    ) -> PyResult<Option<Next<'s>>> {
        if halted(state)? {
            return Ok(None);
        }
        let outputs = state.field("node_outputs")?;
        schedule.advance(
            node_ids(state, "executed")?,
            node_ids(state, "blocked")?,
            |id, live| {
                let Some(out) = lookup(&outputs, id)? else {
                    return Ok(Decision::Pass);
                };
                let ok = out.field("success")?;
                if ok.is_true() && !settled(&ok, &out, steps)? {
                    return Ok(Decision::Hold);
                }
                if !live {
                    return Ok(Decision::Pass);
                }
                let Some(node) = nodes.get_item(id)? else {
                    return Ok(Decision::Pass);
                };
                let next = node.getattr("next")?;
                if !next.is_truthy()? && !node.getattr("branches")?.is_truthy()? {
                    return Ok(Decision::Pass);
                }
                let mut choice = None;
                if ok.is_true() {
                    choice = workflow_branch(&node, &out)?;
                    if choice.is_none() && !next.is_none() {
                        choice = Some(next.str()?.to_string())
                    }
                }
                Ok(Decision::Selected(choice))
            },
        )
    }
    // All route decisions feed the same durable StateGraph channels, including
    // a wait (no writes beyond next_node) and a blocked checkpoint (evidence).
    #[pyfunction]
    fn workflow_schedule_update<'p>(
        schedule: &WorkflowSchedule,
        state: &Obj<'p>,
        nodes: &Bound<'p, PyDict>,
        steps: &Steps<'p>,
    ) -> PyResult<Bound<'p, PyDict>> {
        let py = state.py();
        let Some((target, blocked, missing)) = workflow_advance(schedule, state, nodes, steps)?
        else {
            return Ok(object!(py; next_node:"__end__"));
        };
        let (node, error, hint, message) = match (target, missing) {
            (Some(id), false) => return Ok(object!(py; next_node:id, blocked:blocked)),
            (id, true) => (
                id,
                "条件路由缺少已执行节点的结果证据",
                "检查 checkpoint 中的路由输出后再恢复。",
                "路由证据不完整",
            ),
            (None, false) => (
                Some("__xcagi_schedule__"),
                "LangGraph 无法找到满足依赖与路由条件的后续节点",
                "计划已暂停；请检查依赖和分支证据后重新规划。",
                "计划执行进入死端",
            ),
        };
        Ok(object!(py; next_node:"__end__", blocked:blocked,
            failure:object!(py; node_id:node, error:error, recovery_hint:hint),
            workflow_status:object!(py; state:"blocked", message:message)))
    }

    #[pyfunction]
    fn workflow_route<'p>(
        state: &Obj<'p>,
        targets: &Obj<'p>,
        node_id: Option<&str>,
        steps: &Steps<'p>,
    ) -> PyResult<Obj<'p>> {
        if let Some(id) = node_id {
            if workflow_release(state, id, steps)? && targets.is_truthy()? {
                return Ok(targets.clone());
            }
        } else {
            let target = state.field("next_node")?;
            if target.is_truthy()? {
                let key = target.str()?;
                if targets.contains(&key)? {
                    return Ok(key.into_any());
                }
            }
        }
        Ok(intern!(state.py(), "__end__").clone().into_any())
    }

    // Codex tools/parallel.rs separates gate admission from result publication.
    // Never admit a replayed node. Preserve the host's original payload objects.
    #[pyfunction]
    fn workflow_node_step<'p>(
        schedule: &WorkflowSchedule,
        state: &Bound<'p, PyDict>,
        node_id: &str,
        runtime: &Obj<'p>,
        call: (Obj<'p>, Obj<'p>, Obj<'p>),
        schema: &Obj<'p>,
        internal: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyDict>> {
        let (node, gate, retries) = call;
        let py = state.py();
        for key in ["blocked", "executed"] {
            let ids = state.as_any().field(key)?;
            if ids.truthy()? && ids.contains(node_id)? {
                return Ok(PyDict::new(py));
            }
        }
        let input = state.copy()?;
        input.set_item(intern!(py, "_langgraph_node_id"), node_id)?;
        let result = gate.call_method1(
            intern!(py, "execute"),
            (&node, attr!(runtime, "_execute_node"), input, retries),
        )?;
        let record = runtime.call_method1(intern!(py, "_result_dict"), (&result,))?;
        let output = attr!(result, "output");
        let outputs = PyDict::new(py);
        outputs.set_item(node_id, &output)?;
        let trace = runtime.call_method1(intern!(py, "_trace_entry"), (&result,))?;
        let update = object!(py; executed:vec![node_id], results:vec![record], node_outputs:outputs, workflow_trace:vec![trace]);
        let success = attr!(result, "success");
        if success.is_truthy()? {
            update.set_item(
                intern!(py, "workflow_status"),
                object!(py; state:"running", last_node:node_id),
            )?;
            if !schema.is_none()
                && attr!(schema, "fields").is_truthy()?
                && runtime
                    .call_method1(intern!(py, "_settled_node_success"), (success, &output))?
                    .is_truthy()?
            {
                schema.call_method1(intern!(py, "contribute"), (&update, output, internal))?;
            }
        } else {
            let local = runtime
                .call_method1(intern!(py, "_failure_is_local"), (node, &result))?
                .is_truthy()?;
            let (isolated, affected) = schedule.failure(
                node_id,
                local,
                node_ids(state.as_any(), "executed")?,
                node_ids(state.as_any(), "blocked")?,
            );
            let error = attr!(result, "error");
            let hint = attr!(result, "recovery_hint");
            let failure = object!(py; node_id:node_id, error:&error, recovery_hint:&hint);
            failure.set_item(if isolated { "isolated" } else { "halt" }, true)?;
            update.set_item(intern!(py, "blocked"), affected)?;
            update.set_item(intern!(py, "failure"), failure)?;
            update.set_item(intern!(py,"workflow_status"), object!(py; state:"failed", failed_node_id:node_id, message:error, recovery_hint:hint))?;
        }
        runtime.call_method1(intern!(py, "_emit_state_update"), (result,))?;
        Ok(update)
    }
    native_functions!(pub(crate) register;
        settled, workflow_branch, workflow_release, workflow_advance,
        workflow_schedule_update, workflow_route, workflow_node_step,
    );
}

#[test]
fn requires_complete_route_evidence() {
    use serde_json::json;
    assert!(halted(&&json!({"failure":{"isolated":true,"halt":true}})).unwrap());
    assert!(!halted(&&json!({"failure":{"isolated":true}})).unwrap());
    let plan = WorkflowSchedule::new(
        vec![
            ("a".into(), vec![], vec!["b".into()], false),
            ("b".into(), vec![], vec![], false),
        ],
        vec![0, 1],
    );
    let check = |d: Decision| {
        plan.advance(HashSet::from(["a".into()]), HashSet::new(), |_, _| {
            Ok::<_, ()>(d.clone())
        })
        .unwrap()
    };
    assert!(check(Decision::Hold).is_none());
    assert_eq!(check(Decision::Pass), Some((Some("b"), vec![], true)));
    assert_eq!(
        check(Decision::Selected(None)),
        Some((Some("__end__"), vec!["b"], false))
    );
}
