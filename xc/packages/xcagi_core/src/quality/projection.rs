//! Codex PlanHandler emits PlanUpdate for public checklists. Bind those
//! observations to XCAGI's original event order, separately from execution.
use super::{decomposition_grade, Evidence};
use crate::verification::{flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PyString},
};

type Obj<'py> = Bound<'py, PyAny>;
type Observations<'py> = (Row<'py>, Bound<'py, PyList>, Obj<'py>);
type Reports<'py> = (Row<'py>, Row<'py>, Row<'py>, Row<'py>, Row<'py>);
// Intern once per field rather than allocating two new strings per snapshot row.
fn fields<'py>(py: Python<'py>) -> [&'py Bound<'py, PyString>; 9] {
    [
        intern!(py, "plan_version"),
        intern!(py, "plan_digest"),
        intern!(py, "payload_digest"),
        intern!(py, "goal_digest"),
        intern!(py, "constraints_digest"),
        intern!(py, "thread_id"),
        intern!(py, "turn_id"),
        intern!(py, "generation"),
        intern!(py, "host_attempt"),
    ]
}

macro_rules! record {
    ($py:ident; $($key:ident : $value:expr),+ $(,)?) => {{
        let out = PyDict::new($py);
        $(out.set_item(intern!($py, stringify!($key)), $value)?;)+
        out
    }};
}

#[pyfunction]
pub(super) fn decomposition_snapshot<'py>(
    data: &Obj<'py>,
    event_id: &Obj<'py>,
    plan: &Obj<'py>,
) -> PyResult<Row<'py>> {
    let py = data.py();
    let row = record!(py; event_id: event_id);
    for key in fields(py) {
        row.set_item(key, data.get_item(key)?)?;
    }
    row.set_item("plan", crate::schema::clone_contract(plan)?)?;
    Ok(row)
}

#[pyfunction]
pub(super) fn decomposition_observations<'py>(
    events: &Obj<'py>,
    history: &Obj<'py>,
    digest: &Obj<'py>,
    canonical: &Obj<'py>,
) -> PyResult<Observations<'py>> {
    let py = events.py();
    let public = PyDict::new(py);
    let trace = PyList::empty(py);
    let denied = PyList::empty(py);
    let kind = intern!(py, "runtime.xiaox.turn.plan.updated");
    for (position, event) in events.try_iter()?.enumerate() {
        let event = event?;
        let id = event.getattr(intern!(py, "event_id"))?;
        let name = event.getattr(intern!(py, "event_type"))?;
        if name.eq(kind)? {
            public.set_item(&id, (position, &event))?;
        } else {
            // A repeated identifier resolves to the last event, even when
            // the later event was not a plan update.
            if !public.is_empty() && public.contains(&id)? {
                public.set_item(&id, py.None())?;
            }
            if name.eq(intern!(py, "tool.permission_denied"))?
                && flag(
                    event.getattr(intern!(py, "data"))?.cast()?,
                    "execution_started",
                    true,
                )?
            {
                denied.append(canonical.call1((&id,))?)?;
            }
        }
        trace.append((id, name))?;
    }
    let (mut matched, mut next, mut versions) = (0, 0, 0);
    let valid = if let Ok(rows) = history.cast::<PyList>() {
        versions = rows.len();
        let keys = fields(py);
        'history: for item in rows.iter() {
            let Ok(row) = item.cast::<PyDict>() else {
                break;
            };
            let Some(pair) = public
                .get_item(dict_field!(row, "event_id"))?
                .filter(|p| !p.is_none())
            else {
                break;
            };
            let (index, event): (usize, Obj<'_>) = pair.extract()?;
            if index < next {
                break;
            }
            let data = event.getattr(intern!(py, "data"))?.cast_into::<PyDict>()?;
            for key in keys {
                let get = |r: &Row<'py>| -> PyResult<_> {
                    Ok(r.get_item(key)?.unwrap_or_else(|| py.None().into_bound(py)))
                };
                if get(row)?.ne(get(&data)?)? {
                    break 'history;
                }
            }
            if digest
                .call1((dict_field!(row, "plan"),))?
                .ne(dict_field!(row, "plan_digest"))?
            {
                break;
            }
            next = index + 1;
            matched += 1;
        }
        matched == versions
    } else {
        false
    };
    let missing = public.len() - matched;
    let sdk = record!(py;
        status: if !valid {"FAIL"} else if matched > 0 && missing == 0 {"PASS"} else {"BLOCKED"},
        versions: versions, public_plan_events: public.len(), missing_snapshots: missing,
        evidence_level: if valid && versions > 0 {"FACT"} else {"UNKNOWN"},
        scope: "sdk_public_plan_observations_not_executable_plan_graphs"
    );
    Ok((sdk, denied, canonical.call1((trace,))?))
}

#[pyfunction]
pub(super) fn decomposition_verdict<'py>(
    weights: Vec<(String, u8)>,
    vetoes: Vec<String>,
    flags: (bool, bool, bool, bool, bool, bool, bool),
    reports: Reports<'py>,
    last: &Row<'py>,
    observation: &Row<'py>,
    refs: (Obj<'py>, Bound<'py, PyList>),
) -> PyResult<Row<'py>> {
    let py = last.py();
    let (rules, history, tampered, incomplete, succeeded, unordered, steps) = flags;
    let (goal, review, verification, metrics, sdk) = reports;
    let (goal_ref, denied) = refs;
    let complete = goal.as_any().get_item("completed")?.is_truthy()?;
    let metric = |key: &str| metrics.as_any().get_item(key)?.is_truthy();
    let duplicate = metric("duplicate_write_receipts")? || metric("duplicate_child_receipts")?;
    let checks = match last.get_item("checks")? {
        Some(c) => c.cast_into::<PyDict>()?,
        None => PyDict::new(py),
    };
    let inputs_error = text(&checks, "tool_inputs", "FAIL")?;
    let evidence = Evidence {
        rules,
        history,
        incomplete,
        succeeded,
        complete,
        duplicate,
        inputs_error,
        tampered: tampered || text(&sdk, "status", "FAIL")?,
        inventory: dict_field!(&goal, "inventory_sha256").is_truthy()?,
        observed: complete
            && (denied.is_empty() || !duplicate)
            && observation.as_any().get_item("status")?.eq("PASS")?,
        denied: !denied.is_empty(),
        omitted: dict_field!(&review, "uncovered_sources").is_truthy()?,
        graph_error: unordered || text(&checks, "structure", "FAIL")?,
        checked: !last.is_empty(),
        verified: !inputs_error
            && steps
            && verification.as_any().get_item("accepted")?.is_truthy()?,
    };
    let (status, score, confirmed, grades, verdicts, coverage) =
        decomposition_grade(weights, evidence);
    let dimensions = PyDict::new(py);
    let mut fact = false;
    for (key, maximum, points, result, level, source, basis) in grades {
        fact |= level == "FACT";
        let ids = match source {
            "goal" => PyList::new(py, [&goal_ref])?,
            "plan" if !last.is_empty() => PyList::new(py, [last.as_any().get_item("sha256")?])?,
            "denied" => denied.get_slice(0, denied.len()),
            _ => PyList::empty(py),
        };
        dimensions.set_item(
            key,
            record!(py; maximum:maximum, points:points, status:result,
            evidence_level:level, evidence_refs:ids, basis:basis),
        )?;
    }
    if vetoes.len() != verdicts.len() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "invalid veto count",
        ));
    }
    let veto = PyDict::new(py);
    for (key, verdict) in vetoes.into_iter().zip(verdicts) {
        veto.set_item(key, verdict)?;
    }
    // The type of an empty sum matters to the original canonical digest.
    let result = record!(py; status:status, score:score, dimensions:dimensions, vetoes:veto, coverage:coverage);
    if fact {
        result.set_item("confirmed_points", confirmed)?;
    } else {
        result.set_item("confirmed_points", 0)?;
    }
    Ok(result)
}

// Failure diagnostics are bounded and can never authorize another effect.
#[pyfunction]
pub(super) fn decomposition_adjustment<'py>(report: &Obj<'py>) -> PyResult<Row<'py>> {
    let py = report.py();
    let dimensions = report.get_item("dimensions")?.cast_into::<PyDict>()?;
    let vetoes = PyDict::new(py);
    let failed = PyList::empty(py);
    let unknown = PyList::empty(py);
    for (key, row) in dimensions.iter() {
        let status = row.get_item("status")?;
        if status.eq("FAIL")? {
            failed.append(key)?;
        } else if status.eq("BLOCKED")? {
            unknown.append(key)?;
        }
    }
    for (key, value) in report.get_item("vetoes")?.cast::<PyDict>()?.iter() {
        if value.eq("FAIL")? {
            vetoes.set_item(key, value)?;
        }
    }
    let failures = PyList::empty(py);
    for item in report
        .get_item("failure_attribution")?
        .cast::<PyList>()?
        .iter()
        .take(8)
    {
        let row = item.cast::<PyDict>()?.copy()?;
        row.set_item(
            "affected_node_refs",
            item.get_item("affected_node_refs")?
                .cast::<PyList>()?
                .get_slice(0, 16),
        )?;
        failures.append(row)?;
    }
    Ok(record!(py;
        assessment_sha256:report.get_item("sha256")?, status:report.get_item("status")?,
        adjustment_required:report.get_item("adjustment_required")?, failed_dimensions:failed, vetoes:vetoes,
        unknown_dimensions:unknown, observed_resources:report.get_item("actual_resources")?,
        observed_failures:failures, plan_revision:report.get_item("plan_revision")?,
        sdk_plan_versions:report.get_item("sdk_plan_observations")?.get_item("versions")?,
        schedule_observation:report.get_item("schedule_observation")?
    ))
}
