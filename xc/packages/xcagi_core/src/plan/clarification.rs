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

pub fn question<V: RunData>(run: &V, id: &V) -> Result<Option<V>, V::Error> {
    let Some(step) = find(run, "step_id", id)? else {
        return Ok(None);
    };
    Ok((step.attr("status")?.equals("waiting_user")?
        && step.attr("tool_id")?.equals("clarify")?
        && step.attr("action")?.equals("ask")?)
    .then_some(step))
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

#[cfg(feature = "python")]
pub(super) mod python {
    use pyo3::prelude::*;
    type Obj<'a> = Bound<'a, PyAny>;
    #[pyfunction]
    fn clarification_event_step_id<'a>(event: &Obj<'a>) -> PyResult<Obj<'a>> {
        super::event_step(event)
    }
    #[pyfunction]
    fn question_target<'a>(run: &Obj<'a>, step: &Obj<'a>) -> PyResult<Option<Obj<'a>>> {
        super::target(run, step)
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
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(clarification_event_step_id, m)?)?;
        m.add_function(wrap_pyfunction!(question_target, m)?)?;
        m.add_function(wrap_pyfunction!(waiting_question, m)?)?;
        m.add_function(wrap_pyfunction!(unexecuted_target, m)?)?;
        m.add_function(wrap_pyfunction!(clarification_event, m)?)
    }
}
