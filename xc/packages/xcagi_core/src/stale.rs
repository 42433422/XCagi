//! Respect the newest checkpoint, as in Codex select_input_compaction. A
//! superseded inventory never substitutes for an ineligible goal review.
use crate::verification::{child, text, Row};
use pyo3::{prelude::*, types::PyDict};
use std::collections::BTreeSet;

type Value<'py> = Bound<'py, PyAny>;

// A damaged list or object was never a valid set member. Propagate the
// original TypeError rather than treating a broken control state as open.
fn one_of(value: &Value<'_>, choices: &[&str]) -> PyResult<bool> {
    value.hash()?;
    Ok(value.extract::<&str>().is_ok_and(|s| choices.contains(&s)))
}

/// Discovery checks only the checkpoint. Generic restart must additionally
/// respect the coordinator's generation and its queue or synchronous grant.
#[pyfunction(signature=(metadata, job, inventory, *, now=None, dispatchable=None))]
fn stale_checkpoint(
    metadata: &Row<'_>,
    job: &str,
    inventory: &str,
    now: Option<f64>,
    dispatchable: Option<bool>,
) -> PyResult<bool> {
    let review = child(metadata, job)?.filter(|r| !r.is_empty());
    let reviewing = review.is_some();
    let Some(checkpoint) = review.or(child(metadata, inventory)?) else {
        return Ok(false);
    };
    let state = dict_field!(&checkpoint, "state");
    let states: &[&str] = if reviewing {
        &["running", "pending", "needs_work", "verified", "blocked"]
    } else {
        &["running", "frozen"]
    };
    if !one_of(&state, states)? {
        return Ok(false);
    }
    let Some(now) = now else { return Ok(true) };
    let Some(runtime) = child(metadata, "xiaox_runtime")? else {
        return Ok(false);
    };
    if !text(metadata, "runtime_type", "xiaox")?
        || !dict_field!(&runtime, "coordinator_active").is_truthy()?
        || dict_field!(&checkpoint, "generation").ne(dict_field!(&runtime, "generation"))?
    {
        return Ok(false);
    }
    match dispatchable {
        Some(bound) => Ok(bound),
        None => Ok(dict_field!(runtime, "expires_at")
            .extract::<f64>()
            .unwrap_or(0.0)
            > now),
    }
}

/// A completed intermediate can prove ancestry only. The caller still fences
/// the original task and reads unresolved effects before following the link.
#[pyfunction]
fn stale_handoff(
    run: &Value<'_>,
    command: &Value<'_>,
    live: &Value<'_>,
    ancestor: bool,
) -> PyResult<bool> {
    if !ancestor && !live.contains(run.getattr("status")?)? {
        return Ok(false);
    }
    let meta = run.getattr("metadata")?;
    let meta = meta.cast::<PyDict>()?;
    if dict_field!(meta, "non_retryable").is_truthy()? {
        return Ok(false);
    }
    for (key, field) in [
        ("control", "state"),
        ("xiaox_runtime", "close_reason"),
        ("recovery", "state"),
    ] {
        let Some(section) = meta.get_item(key)? else {
            continue;
        };
        if !section.is_truthy()? {
            continue;
        }
        let value = section.call_method1("get", (field,))?;
        let stop = if key == "recovery" {
            value.eq("manual_reconciliation_required")?
        } else {
            one_of(&value, &["paused", "cancelled"])?
        };
        if stop {
            return Ok(false);
        }
    }
    Ok(command.is_none()
        || !one_of(&command.getattr("status")?, &["requested", "applied"])?
        || !one_of(&command.getattr("action")?, &["pause", "cancel"])?)
}

/// Neither the saved step nor the current tool registration alone can
/// establish idempotence. Retain all uncertain operations in canonical order.
#[pyfunction]
fn stale_interruption(
    metadata: &Row<'_>,
    steps: &Value<'_>,
    effects: Vec<String>,
    tool_spec: &Value<'_>,
) -> PyResult<(&'static str, Option<Vec<String>>)> {
    let mut uncertain: BTreeSet<_> = effects.into_iter().collect();
    for step in steps.try_iter()? {
        let step = step?;
        if step.getattr("status")?.eq("running")? {
            let spec = tool_spec.call1((step.getattr("tool_id")?, step.getattr("action")?))?;
            if !step.getattr("idempotent")?.is_truthy()?
                || spec.is_none()
                || !spec.getattr("idempotent")?.is_truthy()?
            {
                uncertain.insert(step.getattr("step_id")?.extract()?);
            }
        }
    }
    let legacy = ["legacy_planner_run", "legacy_planner_run_with_tools"];
    if !uncertain.is_empty() || one_of(&dict_field!(metadata, "trace_mode"), &legacy)? {
        return Ok(("unknown", Some(uncertain.into_iter().collect())));
    }
    let unsafe_retry = dict_field!(metadata, "non_retryable").is_truthy()?;
    Ok((if unsafe_retry { "unknown" } else { "failed" }, None))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stale_checkpoint, m)?)?;
    m.add_function(wrap_pyfunction!(stale_handoff, m)?)?;
    m.add_function(wrap_pyfunction!(stale_interruption, m)?)
}
