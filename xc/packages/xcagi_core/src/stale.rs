//! As with Codex select_input_compaction, a superseded inventory cannot
//! replace an ineligible goal review. Only the host can fence its generation.
use crate::{
    outcomes::Receipt,
    plan::{required, Record},
};
use std::collections::BTreeSet;

// Malformed unhashable control states must still fail in the host.
fn one_of<V: Receipt>(value: &V, choices: &[&str]) -> Result<bool, V::Error> {
    value.hash_check()?;
    Ok(value.string().is_some_and(|s| choices.contains(&s)))
}

/// A stored callback supersedes the synchronous deadline, even when stale.
/// Never treat another employee's child as proof of a live delivery.
pub fn delivery<V: Receipt + Record>(
    payload: &V,
    before: impl FnOnce(V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    let meta = payload.field("metadata")?;
    if !meta.truthy()?
        || !meta.dictionary()?
        || !meta.marked("admin_employee_key")?
        || !meta.marked("non_retryable")?
    {
        return Ok(false);
    }
    let request = meta.field("task_request")?;
    if !request.field("tool_id")?.equals("employee")?
        || !request.field("action")?.equals("execute")?
    {
        return Ok(false);
    }
    let output = payload.field("final_output")?;
    if output.truthy()? && !output.dictionary()? {
        return Ok(false);
    }
    let receipt = output.field("admin_employee_receipt")?;
    if receipt.is_object() {
        let child = meta.field("admin_employee_child_run_id")?;
        return Ok(child.truthy()? && receipt.field("agent_run_id")?.same(&child)?);
    }
    before(meta.field("admin_employee_receipt_deadline")?)
}

/// Like Codex's live shutdown versus persisted spawn-edge closure, a stopped
/// coordinator may still own its original child. Hydrate only unleased waits.
pub fn parked<V: Receipt + Record>(
    queue: &V,
    load: impl FnOnce() -> Result<(V, V), V::Error>,
    allowed: impl FnOnce(&V) -> Result<bool, V::Error>,
    validate: impl FnOnce(V, V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    let waits = ["waiting_approval", "waiting_input", "waiting_auth"];
    if queue.is_null()
        || !one_of(&required!(queue, "state"), &waits)?
        || required!(queue, "lease_owner").truthy()?
        || required!(queue, "lease_expires_at").truthy()?
        || required!(queue, "heartbeat_at").truthy()?
        || required!(queue, "finished_at").truthy()?
        || required!(queue, "last_error_code").equals("needs_verification")?
    {
        return Ok(false);
    }
    let (run, task) = load()?;
    for (record, field) in [(&run, "run_id"), (&run, "user_id"), (&task, "task_id")] {
        if required!(queue, field).different(&required!(record, field))? {
            return Ok(false);
        }
    }
    let stored = required!(queue, "tenant_id");
    let tenant = required!(task, "tenant_id");
    let same_tenant =
        (stored.truthy()? && stored.same(&tenant)?) || (!stored.truthy()? && tenant.equals("")?);
    if !same_tenant || !required!(run, "intent").equals("xiaox.runtime")? || !allowed(&run)? {
        return Ok(false);
    }
    let meta = required!(run, "metadata");
    let runtime = meta.field("xiaox_runtime")?;
    let result = required!(run, "final_output").field("xiaox_result")?;
    let recovery = meta.field("recovery")?;
    let live = ["running", "waiting_user"];
    let exits = ["running", "waiting_user", "continuation_pending"];
    if !runtime.no("coordinator_active")?
        || meta.marked("non_retryable")?
        || (recovery.truthy()? && !recovery.dictionary()?)
        || recovery.field("state")?.string() == Some("manual_reconciliation_required")
        || (result.truthy()? && !result.dictionary()?)
        || result.marked("reconciliation_required")?
        || !one_of(&result.field("execution_state")?, &live)?
        || !one_of(&result.field("exit_status")?, &exits)?
    {
        return Ok(false);
    }
    validate(run, runtime)
}

/// Pass the nonempty review object, if present, and the inventory snapshot.
/// Discovery needs only the newest checkpoint. A restart also requires
/// the same coordinator generation and a queue or synchronous grant.
pub fn checkpoint<V: Receipt + Record>(
    metadata: &V,
    review: Option<V>,
    inventory: Option<V>,
    now: Option<f64>,
    dispatchable: Option<bool>,
    expires: impl FnOnce(V) -> f64,
) -> Result<bool, V::Error> {
    let reviewing = review.is_some();
    let Some(row) = review.or(inventory) else {
        return Ok(false);
    };
    let states: &[&str] = if reviewing {
        &["running", "pending", "needs_work", "verified", "blocked"]
    } else {
        &["running", "frozen"]
    };
    if !one_of(&row.field("state")?, states)? {
        return Ok(false);
    }
    let Some(now) = now else { return Ok(true) };
    let runtime = metadata.field("xiaox_runtime")?;
    if metadata.field("runtime_type")?.string() != Some("xiaox")
        || !runtime.marked("coordinator_active")?
        || row
            .field("generation")?
            .different(&runtime.field("generation")?)?
    {
        return Ok(false);
    }
    match dispatchable {
        Some(bound) => Ok(bound),
        None => Ok(expires(runtime.field("expires_at")?) > now),
    }
}

/// Completed intermediate runs only prove ancestry. A live stop command
/// or an outstanding manual reconciliation still bars the handoff.
pub fn handoff<V: Receipt + Record>(
    run: &V,
    command: &V,
    ancestor: bool,
    live: impl FnOnce(V) -> Result<bool, V::Error>,
    lookup: impl Fn(V, &'static str) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    if !ancestor && !live(required!(run, "status"))? {
        return Ok(false);
    }
    let meta = required!(run, "metadata");
    if !meta.dictionary()? || meta.marked("non_retryable")? {
        return Ok(false);
    }
    for (key, field) in [
        ("control", "state"),
        ("xiaox_runtime", "close_reason"),
        ("recovery", "state"),
    ] {
        let Some(section) = meta.get(key)? else {
            continue;
        };
        if !section.truthy()? {
            continue;
        }
        let value = lookup(section, field)?;
        let stop = if key == "recovery" {
            value.equals("manual_reconciliation_required")?
        } else {
            one_of(&value, &["paused", "cancelled"])?
        };
        if stop {
            return Ok(false);
        }
    }
    Ok(command.is_null()
        || !one_of(&required!(command, "status"), &["requested", "applied"])?
        || !one_of(&required!(command, "action"), &["pause", "cancel"])?)
}

pub type Interruption = (&'static str, Option<Vec<String>>);
/// Both the recorded step and the current registration must attest
/// idempotence. Hold every uncertain effect in deterministic order.
pub fn interruption<V: Receipt + Record>(
    metadata: &V,
    steps: impl IntoIterator<Item = Result<V, V::Error>>,
    effects: Vec<String>,
    tool_spec: impl Fn(V, V) -> Result<V, V::Error>,
    step_id: impl Fn(&V) -> Result<String, V::Error>,
) -> Result<Interruption, V::Error> {
    let mut uncertain: BTreeSet<_> = effects.into_iter().collect();
    for step in steps {
        let step = step?;
        if let Some(status) = step.attribute("status")? {
            if !status.equals("running")? {
                continue;
            }
            if let (Some(tool), Some(action)) =
                (step.attribute("tool_id")?, step.attribute("action")?)
            {
                let spec = tool_spec(tool, action)?;
                let safe = |v: &V| {
                    v.attribute("idempotent")?
                        .map_or(Ok(false), |value| value.truthy())
                };
                if safe(&step)? && !spec.is_null() && safe(&spec)? {
                    continue;
                }
            }
        }
        uncertain.insert(step_id(&step)?);
    }
    let legacy = ["legacy_planner_run", "legacy_planner_run_with_tools"];
    if !uncertain.is_empty() || one_of(&metadata.field("trace_mode")?, &legacy)? {
        return Ok(("unknown", Some(uncertain.into_iter().collect())));
    }
    Ok((
        if metadata.marked("non_retryable")? {
            "unknown"
        } else {
            "failed"
        },
        None,
    ))
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use crate::verification::{child, Row};
    use pyo3::prelude::*;
    type Value<'py> = Bound<'py, PyAny>;
    #[pyfunction]
    fn stale_delivery(payload: &Value<'_>, now: &Value<'_>, parse: &Value<'_>) -> PyResult<bool> {
        super::delivery(payload, |raw| {
            let deadline = parse.call1((raw,))?;
            Ok(!deadline.is_none() && now.lt(deadline)?)
        })
    }
    #[pyfunction]
    fn stale_parked<'py>(
        queue: &Value<'py>,
        load: &Value<'py>,
        allowed: &Value<'py>,
        validate: &Value<'py>,
    ) -> PyResult<bool> {
        super::parked(
            queue,
            || load.call0()?.extract(),
            |run| allowed.call1((run,))?.is_truthy(),
            |run, runtime| validate.call1((run, runtime))?.extract(),
        )
    }
    #[pyfunction(signature=(metadata,job,inventory,*,now=None,dispatchable=None))]
    fn stale_checkpoint(
        metadata: &Row<'_>,
        job: &str,
        inventory: &str,
        now: Option<f64>,
        dispatchable: Option<bool>,
    ) -> PyResult<bool> {
        super::checkpoint(
            metadata.as_any(),
            child(metadata, job)?
                .filter(|v| !v.is_empty())
                .map(Bound::into_any),
            child(metadata, inventory)?.map(Bound::into_any),
            now,
            dispatchable,
            |expires| expires.extract().unwrap_or(0.0),
        )
    }
    #[pyfunction]
    fn stale_handoff(
        run: &Value<'_>,
        command: &Value<'_>,
        live: &Value<'_>,
        ancestor: bool,
    ) -> PyResult<bool> {
        super::handoff(
            run,
            command,
            ancestor,
            |status| live.contains(status),
            |item, key| item.call_method1("get", (key,)),
        )
    }
    #[pyfunction]
    fn stale_interruption(
        metadata: &Row<'_>,
        steps: &Value<'_>,
        effects: Vec<String>,
        tool_spec: &Value<'_>,
    ) -> PyResult<super::Interruption> {
        super::interruption(
            metadata.as_any(),
            steps.try_iter()?,
            effects,
            |tool, action| tool_spec.call1((tool, action)),
            |step| step.getattr("step_id")?.extract(),
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(stale_delivery, m)?)?;
        m.add_function(wrap_pyfunction!(stale_parked, m)?)?;
        m.add_function(wrap_pyfunction!(stale_checkpoint, m)?)?;
        m.add_function(wrap_pyfunction!(stale_handoff, m)?)?;
        m.add_function(wrap_pyfunction!(stale_interruption, m)?)
    }
}

#[test]
fn stale_review_does_not_revive_old_inventory() {
    use serde_json::json;
    let meta = &json!({
        "runtime_type":"xiaox",
        "xiaox_runtime":{"generation":3,"coordinator_active":true,"expires_at":10}
    });
    let inventory = json!({"state":"frozen","generation":3});
    let review = json!({"state":"pending","generation":2});
    let claimed = |r, queue| {
        checkpoint(&meta, r, Some(&inventory), Some(10.), queue, |t| {
            t.as_f64().unwrap()
        })
        .unwrap()
    };
    assert!(!claimed(Some(&review), Some(true)));
    assert!(!claimed(None, None));
    assert!(claimed(None, Some(true)));
}
