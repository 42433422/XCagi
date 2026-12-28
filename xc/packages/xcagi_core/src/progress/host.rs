use crate::verification::Row;
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyDict, PyList, PySet, PyString},
};
use std::collections::BTreeSet;

type Value<'py> = Bound<'py, PyAny>;

#[pyfunction]
fn admit_react_turn(state: &Row<'_>) -> PyResult<()> {
    let reason = dict_field!(state, "blocked_reason");
    if reason.is_truthy()? {
        return Err(PyValueError::new_err(reason.unbind()));
    }
    let py = state.py();
    let (counter, budget) = if dict_field!(state, "repairing").is_truthy()? {
        (intern!(py, "repair_turns"), intern!(py, "repair"))
    } else {
        (intern!(py, "execution_turns"), intern!(py, "execution"))
    };
    let used = state.as_any().get_item(counter)?;
    let allowed = state
        .as_any()
        .get_item(intern!(py, "limits"))?
        .get_item(budget)?;
    let next = super::admit(
        used.extract()?,
        allowed.extract()?,
        budget.to_str()? == "repair",
    )
    .map_err(PyValueError::new_err)?;
    state.set_item(counter, next)
}

/// Judge only new evidence and the original stall limits. The host owns
/// event ordering and publishes the previous strategy before changing it.
#[pyfunction]
fn react_progress(state: &Value<'_>, facts: &Bound<'_, PyList>) -> PyResult<&'static str> {
    let py = state.py();
    let previous = state.get_item(intern!(py, "facts"))?;
    if !facts.is_empty() || !previous.is_empty()? {
        let prior = py.get_type::<PySet>().call1((previous,))?;
        for fact in facts {
            if !prior.contains(fact)? {
                state.set_item(intern!(py, "facts"), facts)?;
                state.set_item(intern!(py, "no_progress"), 0)?;
                return Ok("progress");
            }
        }
    }
    state.set_item(intern!(py, "repairing"), true)?;
    let stalled = intern!(py, "no_progress");
    let switches = intern!(py, "strategy_switches");
    let limits = state.get_item(intern!(py, "limits"))?;
    let (attempt, decision) = super::stall(
        state.get_item(stalled)?.extract()?,
        limits.get_item(stalled)?.extract()?,
        state.get_item(switches)?.extract()?,
        limits.get_item(switches)?.extract()?,
    );
    state.set_item(stalled, attempt)?;
    Ok(decision)
}

#[pyfunction]
fn repair_tasks<'py>(
    goals: &Bound<'py, PyList>,
    rows: &Row<'py>,
    version: &Value<'py>,
    actions: &Value<'py>,
    reply: &Value<'py>,
) -> PyResult<(Vec<Row<'py>>, &'static str)> {
    let py = goals.py();
    let cache = PyDict::new(py);
    let mut tasks = Vec::with_capacity(goals.len());
    let mut channel = "reply";
    for goal in goals {
        let status = goal.getattr("status")?;
        if status.eq("not_applicable")? {
            continue;
        }
        let kind = goal.getattr("kind")?;
        let business = matches!(kind.extract::<&str>()?, "read" | "write");
        let completed = status.ne("unmet")?;
        let ids = goal.getattr("evidence_ids")?;
        let versions = PyDict::new(py);
        let mut missing = BTreeSet::new();
        let mut affected = BTreeSet::new();
        let mut conflict = false;
        for id in ids.cast::<PyList>()? {
            let Some(row) = rows.get_item(&id)? else {
                if business {
                    missing.insert(id.extract::<String>()?);
                }
                continue;
            };
            if !cache.contains(&id)? {
                cache.set_item(&id, version.call1((&row,))?)?;
            }
            versions.set_item(&id, cache.as_any().get_item(&id)?)?;
            let receipt = dict_field!(row.cast::<PyDict>()?, "receipt");
            if !receipt.is_truthy()? {
                continue;
            }
            let manifest = dict_field!(receipt.cast::<PyDict>()?, "result_manifest");
            if !manifest.is_truthy()? {
                continue;
            }
            let manifest = manifest.cast::<PyDict>()?;
            conflict |= dict_field!(manifest, "conflicts").is_truthy()?;
            if let Some(runs) = manifest.get_item("affected_run_ids")? {
                for item in runs.try_iter()? {
                    if let Ok(id) = item?.cast_into::<PyString>() {
                        affected.insert(id.to_str()?.to_owned());
                    }
                }
            }
        }
        let (evidence, failure) = super::repair_task(
            business,
            completed,
            conflict,
            versions.is_empty() || !missing.is_empty(),
        );
        if super::needs_action(evidence, completed) {
            channel = "host_tools";
        }
        let task = PyDict::new(py);
        for key in ["goal_id", "source_id", "kind", "reason"] {
            task.set_item(key, goal.getattr(key)?)?;
        }
        task.set_item("requirement", goal.getattr("source")?)?;
        task.set_item("completed", completed)?;
        task.set_item("evidence", evidence)?;
        task.set_item("steps", if business { actions } else { reply })?;
        task.set_item("evidence_ids", ids)?;
        task.set_item("missing_evidence_ids", PyList::new(py, missing)?)?;
        task.set_item("evidence_versions", versions)?;
        task.set_item("affected_run_ids", PyList::new(py, affected)?)?;
        task.set_item("failure_kind", failure)?;
        tasks.push(task);
    }
    Ok((tasks, channel))
}

#[pyfunction]
fn requires_actions(state: &Row<'_>) -> PyResult<bool> {
    let repair = dict_field!(state, "repair");
    if !repair.is_truthy()? {
        return Ok(false);
    }
    // A damaged checkpoint must not silently become a reply-only task.
    if let Some(tasks) = repair.cast::<PyDict>()?.get_item("tasks")? {
        for task in tasks.try_iter()? {
            let task = task?;
            if super::needs_action(
                task.get_item("evidence")?.extract()?,
                task.get_item("completed")?.is_truthy()?,
            ) {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(requires_actions, m)?)?;
    m.add_function(wrap_pyfunction!(admit_react_turn, m)?)?;
    m.add_function(wrap_pyfunction!(react_progress, m)?)?;
    m.add_function(wrap_pyfunction!(repair_tasks, m)?)
}
