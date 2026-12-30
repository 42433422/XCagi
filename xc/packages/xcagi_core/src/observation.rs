//! Like Codex FunctionCallOutputPayload, keep the transport success bit
//! separate from host evidence. Approval and input waits survive projection.
use crate::verification::{business_completion, Report};

pub type Authority = (&'static str, &'static str, &'static str);

/// Proof labels are derived solely from host-bound receipts or recorded events.
pub fn authority(source: &str, classification: &str, proof: &str) -> Authority {
    if source == "model" {
        return ("inference", "model_inference", "inferred");
    }
    let (trust, confidence, factual) = match proof {
        "verified" => ("independent_verification", "verified", true),
        "checked" => ("host_contract_checked", "reported", true),
        "receipt" => ("original_execution_receipt", "reported", source != "tool"),
        "event" => ("recorded_source_event", "reported", source != "tool"),
        _ => ("unverified", "unknown", false),
    };
    let kind = match classification {
        "fact" if factual => "fact",
        "inference" => "inference",
        _ => "unknown",
    };
    (kind, trust, confidence)
}

pub fn status<R: Report>(
    output: &R,
    report: &R,
    pending: &'static str,
    uncertain: bool,
    accepted: bool,
) -> Result<(&'static str, &'static str, bool), R::Error> {
    let wait = if pending.is_empty()
        && output.yes("requires_user_decision")?
        && output.marked("question")?
    {
        "waiting_input"
    } else {
        pending
    };
    if !wait.is_empty() {
        return Ok(("unknown", wait, false));
    }
    if uncertain || !accepted {
        return Ok(("unknown", "unknown", false));
    }
    if !output.yes("success")? {
        return Ok(("fact", "failed", false));
    }
    let effect = report.text("status", "verified")?
        && business_completion(report)?
        && report.field("checks")?.any(|check| {
            let evidence = check.field("evidence")?;
            Ok(evidence.yes("business_effect_verified")?
                || evidence.yes("business_execution_verified")?)
        })?;
    Ok(("fact", "completed", effect))
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::{
        envelopes::python_rows,
        outcomes::{Outcome, Receipt},
    };
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet, PyType},
    };

    #[pyfunction]
    fn observation_authority(
        source: &str,
        classification: &str,
        proof: &str,
        body: &Bound<'_, PyDict>,
    ) -> PyResult<Authority> {
        let result = authority(source, classification, proof);
        if result.0 != "fact" && body.as_any().yes("success")? {
            body.set_item("reported_success", true)?;
            body.set_item("success", false)?;
            body.set_item("status", "unknown")?;
        }
        if result.1 != "independent_verification" {
            body.set_item("business_effect_verified", false)?;
        }
        Ok(result)
    }

    #[pyfunction]
    fn tool_observation<'p>(
        output: &Bound<'p, PyDict>,
        report: &Bound<'p, PyAny>,
        steps: &Bound<'p, PyType>,
        accepted: bool,
    ) -> PyResult<Bound<'p, PyDict>> {
        // Embedded executions may veto success, never impose their own wait.
        let scan = |include| Outcome::scan(python_rows(output, steps, include), !include, true);
        let pending = scan(false)?.project().1;
        let uncertain = scan(true)?.project().2;
        let (kind, state, effect) = status(output.as_any(), report, pending, uncertain, accepted)?;
        let fields = PyDict::new(output.py());
        fields.set_item("knowledge_kind", kind)?;
        fields.set_item("success", state == "completed")?;
        fields.set_item("status", state)?;
        fields.set_item("business_effect_verified", effect)?;
        fields.set_item(
            "recovery_action",
            if state == "unknown" {
                "read_original_receipt"
            } else {
                "none"
            },
        )?;
        let actions = if state == "completed" {
            vec![]
        } else {
            vec!["read_original_receipt", "independent_verification"]
        };
        fields.set_item("allowed_recovery_actions", actions)?;
        Ok(fields)
    }

    type Obj<'p> = Bound<'p, PyAny>;

    #[inline]
    fn value<'p>(data: &Obj<'p>, key: &Bound<'p, pyo3::types::PyString>) -> PyResult<Obj<'p>> {
        let py = data.py();
        match data.cast_exact::<PyDict>() {
            Ok(row) => Ok(row
                .get_item(key)?
                .unwrap_or_else(|| py.None().into_bound(py))),
            Err(_) => data.call_method1(intern!(py, "get"), (key,)),
        }
    }

    #[inline]
    fn recorded<'p>(event: &Obj<'p>, protocol: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
        let py = event.py();
        if !event
            .getattr(intern!(py, "event_type"))?
            .eq(intern!(py, "observation.recorded"))?
        {
            return Ok(None);
        }
        let data = event.getattr(intern!(py, "data"))?;
        let tag = value(&data, intern!(py, "protocol"))?;
        Ok(tag.eq(protocol)?.then_some(data))
    }

    fn snapshot<'p>(
        copy: &Obj<'p>,
        data: &Obj<'p>,
        event: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyDict>> {
        let key = intern!(event.py(), "sequence");
        let row = copy.call1((data,))?.cast_into::<PyDict>()?;
        row.set_item(key, event.getattr(key)?)?;
        Ok(row)
    }

    // Like rollout reconstruction, replay the original events in commit order.
    // Only the writer may assign missing ordinals, after validating the entire log.
    #[pyfunction]
    fn commit_observations<'p>(
        run: &Obj<'p>,
        events: &Bound<'p, PyList>,
        protocol: &Obj<'p>,
        copy: &Obj<'p>,
    ) -> PyResult<()> {
        let py = run.py();
        let by_step = PyDict::new(py);
        let mut count = 0;
        for (i, event) in events.iter().enumerate() {
            let key = intern!(py, "sequence");
            if !event.getattr(key)?.is_truthy()? {
                event.setattr(key, i + 1)?;
            }
            if let Some(data) = recorded(&event, protocol)? {
                count += 1;
                let id = value(&data, intern!(py, "step_id"))?;
                let id = if id.is_truthy()? {
                    id.str()?
                } else {
                    intern!(py, "").clone()
                };
                let rows = by_step.call_method1("setdefault", (&id, PyList::empty(py)))?;
                rows.cast::<PyList>()?
                    .append(snapshot(copy, &data, &event)?)?;
            }
        }
        for step in run.getattr("steps")?.try_iter()? {
            let step = step?;
            let rows = PyList::empty(py);
            for row in step.getattr("observations")?.try_iter()? {
                let row = row?;
                if value(&row, intern!(py, "protocol"))?.ne(protocol)? {
                    rows.append(row)?;
                }
            }
            if let Some(saved) = by_step.get_item(step.getattr("step_id")?)? {
                rows.call_method1("extend", (saved,))?;
            }
            step.setattr("observations", rows)?;
        }
        if count != 0 {
            run.getattr("metadata")?
                .set_item("observation_count", count)?;
        }
        Ok(())
    }

    #[pyfunction]
    fn observation_view<'p>(
        events: &Bound<'p, PyList>,
        protocol: &Obj<'p>,
        copy: &Obj<'p>,
        parse: &Obj<'p>,
        now: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyList>> {
        let py = events.py();
        let rows = PyList::empty(py);
        let unknown = intern!(py, "unknown");
        for event in events.iter() {
            let Some(data) = recorded(&event, protocol)? else {
                continue;
            };
            let row = snapshot(copy, &data, &event)?;
            let expires = row.as_any().get_item(intern!(py, "expires_at"))?;
            let expired = parse.call1((expires,))?.le(now)?;
            let freshness = if expired {
                intern!(py, "expired")
            } else {
                intern!(py, "fresh")
            };
            row.set_item(intern!(py, "freshness"), freshness)?;
            row.set_item(intern!(py, "recollection_required"), expired)?;
            if expired {
                row.set_item(intern!(py, "knowledge_kind"), unknown)?;
                row.set_item(intern!(py, "confidence_level"), unknown)?;
                row.set_item(intern!(py, "observed_status"), dict_field!(&row, "status"))?;
                row.set_item(intern!(py, "status"), unknown)?;
                row.set_item(intern!(py, "success"), false)?;
                row.set_item(
                    intern!(py, "recovery_action"),
                    intern!(py, "read_original_receipt"),
                )?;
            }
            rows.append(row)?;
        }
        Ok(rows)
    }

    #[pyfunction]
    fn observation_count<'p>(events: &Bound<'p, PyList>, protocol: &Obj<'p>) -> PyResult<usize> {
        events.iter().try_fold(0, |n, event| {
            Ok(n + usize::from(recorded(&event, protocol)?.is_some()))
        })
    }

    #[pyfunction]
    fn missing_observations<'p>(
        run: &Obj<'p>,
        protocol: &Obj<'p>,
        source_id: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyList>> {
        let py = run.py();
        let observed = PySet::empty(py)?;
        for event in run.getattr("events")?.cast::<PyList>()?.iter() {
            if let Some(data) = recorded(&event, protocol)? {
                observed.add(value(&data, intern!(py, "source_id"))?)?;
            }
        }
        let missing = PyList::empty(py);
        for call in run.getattr("tool_calls")?.try_iter()? {
            let call = call?;
            let state = call.getattr("status")?;
            if (state.eq("completed")? || state.eq("failed")?)
                && !observed.contains(source_id.call1((&call,))?)?
            {
                missing.append(call.getattr("call_id")?)?;
            }
        }
        Ok(missing)
    }

    // Codex handle_turn_plan_update projects the public checklist, separately
    // from tool results. Never expose step text or include SDK explanations.
    #[pyfunction]
    fn plan_step_counts<'p>(plan: &Obj<'p>) -> PyResult<(usize, Bound<'p, PyDict>)> {
        use crate::context::View;
        use pyo3::types::IntoPyDict;
        let mut counts = indexmap::IndexMap::<_, usize>::new();
        for step in plan.list().into_iter().flatten().filter(View::is_object) {
            let status = value(&step, intern!(plan.py(), "status"))?;
            status.hash()?; // Match malformed, unhashable statuses at the Python boundary.
            let key = match status.string() {
                Some("pending") => "pending",
                Some("inProgress") => "inProgress",
                Some("completed") => "completed",
                _ => "unknown",
            };
            *counts.entry(key).or_default() += 1;
        }
        Ok((counts.values().sum(), counts.into_py_dict(plan.py())?))
    }

    // An SDK plan belongs to a running turn. Check that authority before
    // allowing even a replay; one ledger pass resolves both identity and version.
    #[pyfunction]
    fn plan_observation_version<'p>(
        events: &Bound<'p, PyList>,
        metadata: &Obj<'p>,
        data: &Bound<'p, PyDict>,
        event_id: &Obj<'p>,
        kind: &Obj<'p>,
        terminal: bool,
    ) -> PyResult<(usize, &'static str)> {
        use crate::context::View;
        let py = data.py();
        let id = data.as_any().get_item("turn_id")?;
        let thread = data.as_any().get_item("thread_id")?;
        let attempt = data.as_any().get_item("round")?;
        let generation = metadata.field("generation")?;
        let turns = metadata.field("lifecycle")?.field("turns")?;
        let turn = match turns.cast::<PyDict>() {
            Ok(rows) => rows.get_item(&id)?.unwrap_or_else(|| metadata.null()),
            Err(_) => metadata.null(),
        };
        if terminal
            || metadata.yes("revoked")?
            || metadata.field("thread_id")?.ne(thread)?
            || metadata.field("turn_id")?.ne(id)?
            || !turn.text("state", "running")?
            || turn.field("generation")?.ne(generation)?
            || turn.field("host_attempt")?.ne(attempt)?
        {
            return Ok((0, "计划观察未绑定当前已授权原生轮次"));
        }
        data.set_item("generation", turn.get_item("generation")?)?;
        data.set_item("host_attempt", turn.get_item("host_attempt")?)?;
        let mut version = 1;
        for event in events.iter() {
            if event.getattr(intern!(py, "event_id"))?.eq(event_id)? {
                let previous = event.getattr(intern!(py, "data"))?;
                if value(&previous, intern!(py, "payload_digest"))?
                    .ne(dict_field!(data, "payload_digest"))?
                {
                    return Ok((0, "相同计划身份出现不同原始观察"));
                }
                return Ok((0, ""));
            }
            version += usize::from(event.getattr(intern!(py, "event_type"))?.eq(kind)?);
        }
        Ok((version, ""))
    }

    native_functions!(pub(crate) register; observation_authority, tool_observation, commit_observations, observation_view, observation_count, missing_observations, plan_step_counts, plan_observation_version);
}
