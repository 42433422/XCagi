//! Codex TurnState accepts input for the original pending request. XCAGI
//! additionally binds durable deadlines to a target with no execution history.
use crate::dimensions::RunData;

fn find<V: RunData>(run: &V, key: &'static str, id: &V) -> Result<Option<V>, V::Error> {
    for entry in run.attr("steps")?.entries()? {
        let step = entry?;
        if step.attr(key)?.same(id)? {
            return Ok(Some(step));
        }
    }
    Ok(None)
}

pub fn target<V: RunData>(run: &V, step: &V) -> Result<Option<V>, V::Error> {
    find(
        run,
        "node_id",
        &step.attr("params")?.field("target_node_id")?,
    )
}

fn asks<V: RunData>(step: &V) -> Result<bool, V::Error> {
    Ok(step.attr("tool_id")?.equals("clarify")? && step.attr("action")?.equals("ask")?)
}

pub fn question<V: RunData>(run: &V, id: &V) -> Result<Option<V>, V::Error> {
    let Some(step) = find(run, "step_id", id)? else {
        return Ok(None);
    };
    Ok((step.attr("status")?.equals("waiting_user")? && asks(&step)?).then_some(step))
}

pub fn unexecuted<V: RunData>(run: &V, id: &V) -> Result<Option<(V, V)>, V::Error> {
    let Some(step) = question(run, id)? else {
        return Ok(None);
    };
    let Some(target) = target(run, &step)? else {
        return Ok(None);
    };
    if !target.attr("status")?.equals("pending")? || target.attr("attempt_count")?.truthy()? {
        return Ok(None);
    }
    let target_id = target.attr("step_id")?;
    for call in run.attr("tool_calls")?.entries()? {
        let call_id = call?.attr("step_id")?;
        if call_id.same(id)? || call_id.same(&target_id)? {
            return Ok(None);
        }
    }
    Ok(Some((step, target)))
}

pub fn event_step<V: RunData>(event: &V) -> Result<V, V::Error> {
    event.attr("data")?.field("clarification")?.field("step_id")
}

// Re-rendering must not renew a historical question. Publishing checks the
// originating run, and redemption additionally checks the exact wait event.
pub fn event<V: RunData>(
    events: &V,
    id: &V,
    run: Option<&V>,
    receipt: Option<&V>,
) -> Result<Option<V>, V::Error> {
    let run_id = run.map(|v| v.attr("run_id")).transpose()?;
    let wait = receipt.map(|v| v.field("wait_event")).transpose()?;
    for entry in events.entries()? {
        let e = entry?;
        if let Some(key) = &wait {
            if e.attr("event_id")?.different(key)? {
                continue;
            }
        }
        if let Some(key) = &run_id {
            if e.attr("run_id")?.different(key)? {
                continue;
            }
        }
        if e.attr("event_type")?
            .equals("step.clarification_required")?
            && event_step(&e)?.same(id)?
        {
            return Ok(Some(e));
        }
    }
    Ok(None)
}

// Codex TurnState keys pending input by request. Here a question can only
// defer fields on the original node via an explicit confirmation edge.
pub fn confirmed<V: RunData>(question: &V, target: &str) -> Result<bool, V::Error> {
    let edges = question.attr("branches")?;
    if edges.truthy()? {
        for edge in edges.entries()? {
            let edge = edge?;
            if edge.attr("target")?.string() == Some(target) {
                let rule = edge.attr("condition")?;
                if rule.field("key")?.equals("answer_confirmed")? && rule.field("equals")?.is_true()
                {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

#[cfg(test)]
#[test]
fn field_deferral_requires_the_original_positive_edge() {
    for value in [
        serde_json::json!(true),
        serde_json::json!(1),
        serde_json::json!(false),
    ] {
        let node = serde_json::json!({"branches":[{"target":"a","condition":{"key":"answer_confirmed","equals":value}}]});
        assert_eq!(confirmed(&&node, "a").unwrap(), value == true);
        assert!(!confirmed(&&node, "b").unwrap());
    }
}

#[cfg(feature = "python")]
pub(super) mod python {
    use pyo3::prelude::*;
    type Obj<'a> = Bound<'a, PyAny>;
    use crate::context::View;
    use crate::dimensions::RunData;
    use pyo3::intern;
    use pyo3::types::{PyDict, PyInt, PyList, PySet, PyString};

    type Row<'a> = Bound<'a, PyDict>;
    fn append<'a>(index: &Row<'a>, key: &Obj<'a>, item: &Obj<'a>) -> PyResult<()> {
        match index.get_item(key)? {
            Some(group) => group.cast::<PyList>()?.append(item),
            None => index.set_item(key, PyList::new(index.py(), [item])?),
        }
    }

    // Keep native strings in their original representation across both passes.
    fn target_key<'a>(node: &Obj<'a>) -> PyResult<Option<Bound<'a, PyString>>> {
        if super::asks(node)? {
            let value = node.attr("params")?.field("target_node_id")?;
            if value.is_truthy()? {
                return Ok(Some(value.str()?));
            }
        }
        Ok(None)
    }

    #[pyfunction]
    fn plan_question_index<'a>(nodes: &Obj<'a>) -> PyResult<(Option<String>, Row<'a>)> {
        let py = nodes.py();
        let index = PyDict::new(py);
        let mut ids = None;
        for entry in nodes.try_iter()? {
            let node = entry?;
            let Some(target) = target_key(&node)? else {
                continue;
            };
            let known = match &ids {
                Some(v) => v,
                None => {
                    let keys = PySet::empty(py)?;
                    for candidate in nodes.try_iter()? {
                        keys.add(candidate?.attr("node_id")?)?;
                    }
                    ids.insert(keys)
                }
            };
            if !known.contains(&target)? || !super::confirmed(&node, &target.to_cow()?)? {
                let id = node.attr("node_id")?.str()?;
                return Ok((
                    Some(format!("澄清节点 {id} 未安全绑定到目标节点 {target}")),
                    PyDict::new(py),
                ));
            }
            let detail = node.attr("params")?.field("clarification")?;
            if detail.is_object() {
                append(&index, target.as_any(), &detail)?;
            }
        }
        Ok((None, index))
    }

    // Materialize exceptions only for an admitted action. Later nodes may
    // never reach that point, and two nodes must never share a mutable set.
    #[pyfunction]
    fn deferred_plan_fields<'a>(details: &Bound<'a, PyList>) -> PyResult<Bound<'a, PySet>> {
        let py = details.py();
        let fields = PySet::empty(py)?;
        let add = |item: Obj<'a>| -> PyResult<()> {
            if item.is_string() || item.is_instance_of::<PyInt>() {
                let key = item.str()?;
                if key.call_method0(intern!(py, "strip"))?.is_truthy()? {
                    fields.add(key)?;
                }
            }
            Ok(())
        };
        for detail in details.iter() {
            match detail.field("reason")?.string() {
                Some("ambiguous_target") => add(detail.field("field")?)?,
                Some("missing_required") => {
                    if let Some(keys) = detail.field("missing_fields")?.list() {
                        for key in keys {
                            add(key)?;
                        }
                    }
                }
                _ => (),
            }
        }
        Ok(fields)
    }

    #[pyfunction]
    fn bind_plan_questions<'a>(nodes: &Obj<'a>, requests: &Obj<'a>) -> PyResult<Vec<Obj<'a>>> {
        let py = nodes.py();
        let pending = PyDict::new(py);
        for entry in nodes.try_iter()? {
            let node = entry?;
            if let Some(key) = target_key(&node)? {
                append(&pending, key.as_any(), &node)?;
            }
        }
        let used = PySet::empty(py)?;
        let mut remaining = Vec::new();
        'request: for entry in requests.try_iter()? {
            let item = entry?;
            let key = item.field("node_id")?;
            if !key.is_truthy()? {
                remaining.push(item);
                continue;
            }
            if let Some(group) = pending.get_item(key.str()?)? {
                for node in group.cast::<PyList>()?.iter() {
                    let id = node.attr("node_id")?;
                    if used.contains(&id)? {
                        continue;
                    }
                    let params = node.attr("params")?.cast_into::<PyDict>()?;
                    let reason = params.as_any().field("clarification")?.field("reason")?;
                    if !reason.is_none()
                        && !reason.eq(intern!(py, ""))?
                        && !reason.eq(item.field("reason")?)?
                    {
                        continue;
                    }
                    used.add(id)?;
                    let params = params.copy()?;
                    let detail = item.cast::<PyDict>()?.copy()?;
                    let mut q = item.field("question")?;
                    if !q.is_truthy()? {
                        q = params.as_any().field("question")?;
                    }
                    let text = if q.is_truthy()? {
                        q.str()?
                    } else {
                        intern!(py, "").clone()
                    };
                    detail.set_item(intern!(py, "question"), &text)?;
                    params.set_item(intern!(py, "question"), text)?;
                    params.set_item(intern!(py, "clarification"), detail)?;
                    node.setattr(intern!(py, "params"), params)?;
                    continue 'request;
                }
            }
            remaining.push(item);
        }
        Ok(remaining)
    }
    #[pyfunction]
    fn clarification_event_step_id<'a>(event: &Obj<'a>) -> PyResult<Obj<'a>> {
        super::event_step(event)
    }
    #[pyfunction]
    fn question_target<'a>(run: &Obj<'a>, step: &Obj<'a>) -> PyResult<Option<Obj<'a>>> {
        super::target(run, step)
    }
    // Locating a wait may use the node alias. Accepting an answer still
    // requires waiting_question's exact step ID on the original waiting run.
    #[pyfunction]
    fn plan_waiting_step<'a>(
        run: &Obj<'a>,
        wanted: &Bound<'a, PyString>,
    ) -> PyResult<Option<Obj<'a>>> {
        for entry in run.attr("steps")?.entries()? {
            let step = entry?;
            if !step.attr("status")?.equals("waiting_user")? {
                continue;
            }
            if !wanted.is_truthy()?
                || PySet::new(run.py(), [step.attr("step_id")?, step.attr("node_id")?])?
                    .contains(wanted)?
            {
                return Ok(Some(step));
            }
        }
        Ok(None)
    }

    /// An untargeted confirmation resumes the existing graph, including earlier previews.
    #[pyfunction]
    fn is_plan_confirmation(step: &Obj<'_>) -> PyResult<bool> {
        if !super::asks(step)? {
            return Ok(false);
        }
        let params = step.attr("params")?;
        let get = intern!(step.py(), "get");
        let target = params.call_method1(get, (intern!(step.py(), "target_node_id"),))?;
        if target.is_truthy()?
            && target
                .str()?
                .call_method0(intern!(step.py(), "strip"))?
                .is_truthy()?
        {
            return Ok(false);
        }
        let detail = params.call_method1(get, (intern!(step.py(), "clarification"),))?;
        Ok(!detail.is_object() || !detail.is_truthy()?)
    }

    /// Only an untouched, standalone planning question may be replaced.
    #[pyfunction]
    fn standalone_plan_question<'a>(
        run: &Obj<'a>,
        step: &Obj<'a>,
        plan: &Obj<'a>,
    ) -> PyResult<bool> {
        let metadata = plan.attr("metadata")?;
        if !metadata.field("planning_clarification")?.is_true() {
            return Ok(false);
        }
        let nodes = plan.attr("nodes")?;
        let steps = run.attr("steps")?;
        if nodes.len()? != 1 || steps.len()? != 1 {
            return Ok(false);
        }
        let node = nodes.get_item(0)?;
        let params = step.attr("params")?;
        let scope = PyDict::new(run.py());
        scope.set_item("reason", "planning_scope")?;
        let first = steps.get_item(0)?;
        Ok(first.attr("step_id")?.eq(step.attr("step_id")?)?
            && run.attr("status")?.eq(step.attr("status")?)?
            && step.attr("status")?.equals("waiting_user")?
            && !run.attr("tool_calls")?.is_truthy()?
            && super::asks(step)?
            && params.field("clarification")?.eq(scope)?
            && !params.field("target_node_id")?.is_truthy()?
            && node.attr("node_id")?.eq(step.attr("node_id")?)?
            && node.attr("params")?.eq(params)?
            && !node.attr("depends_on")?.is_truthy()?
            && !node.attr("branches")?.is_truthy()?
            && node.attr("next")?.is_none())
    }

    #[pyfunction]
    fn waiting_question<'a>(run: &Obj<'a>, step_id: &Obj<'a>) -> PyResult<Option<Obj<'a>>> {
        if !run.getattr("status")?.eq("waiting_user")? {
            return Ok(None);
        }
        super::question(run, step_id)
    }
    #[pyfunction]
    fn unexecuted_target<'a>(
        run: &Obj<'a>,
        step_id: &Obj<'a>,
    ) -> PyResult<Option<(Obj<'a>, Obj<'a>)>> {
        super::unexecuted(run, step_id)
    }
    #[pyfunction(signature=(events, id, run=None, receipt=None))]
    fn clarification_event<'a>(
        events: &Obj<'a>,
        id: &Obj<'a>,
        run: Option<&Obj<'a>>,
        receipt: Option<&Obj<'a>>,
    ) -> PyResult<Option<Obj<'a>>> {
        super::event(events, id, run, receipt)
    }
    native_functions!(pub(crate) register;
        clarification_event_step_id, question_target, waiting_question, unexecuted_target,
        clarification_event, plan_question_index, deferred_plan_fields, bind_plan_questions,
        plan_waiting_step, is_plan_confirmation, standalone_plan_question,
    );
}
