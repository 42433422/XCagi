//! Like Codex QueueService::start, bind the original queued input, not a
//! caller-supplied source. XCAGI also verifies the series, turn and frozen call.
use crate::{
    plan::{required, same_call},
    surface::Source,
};

/// Own the civil calendar in Rust. Resolve only matching dates against the
/// enrolled IANA zone on the host. A skipped local date can cost a whole month.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn employee_cron_dates(
    ordinal: i32,
    weekdays: Vec<u8>,
    monthdays: Vec<u8>,
    direction: i8,
) -> Vec<i32> {
    use chrono::{Datelike, NaiveDate};
    let monthly = !monthdays.is_empty();
    let horizon = if monthly { 93 } else { 8 };
    let step = if direction < 0 { -1 } else { 1 };
    (0..horizon)
        .map(|i| i * step)
        .filter(|offset| {
            ordinal
                .checked_add(*offset)
                .and_then(NaiveDate::from_num_days_from_ce_opt)
                .is_some_and(|date| {
                    if monthly {
                        monthdays.contains(&(date.day() as u8))
                    } else {
                        weekdays.contains(&(date.weekday().number_from_monday() as u8))
                    }
                })
        })
        .collect()
}

#[test]
fn civil_slots_keep_elapsed_day_and_skip_missing_month_ends() {
    use employee_cron_dates as dates;
    assert_eq!(dates(1, vec![1], vec![], 0), [0, 7]);
    assert_eq!(dates(2, vec![1], vec![], -1), [-1]);
    let feb = chrono::NaiveDate::from_ymd_opt(2024, 2, 1).unwrap();
    let start = chrono::Datelike::num_days_from_ce(&feb);
    assert_eq!(dates(start, vec![], vec![31], 1), [59]);
    assert_eq!(dates(start, vec![], vec![29], 1), [28, 57, 88]);
}

type Keys = (String, String, String);

pub fn correlated<V: Source>(
    run: &V,
    incoming: &V,
    plan: &V,
    identify: impl FnOnce(&V, &V, &V) -> Result<Option<Keys>, V::Error>,
    fingerprint: impl FnOnce(&V) -> Result<String, V::Error>,
) -> Result<bool, V::Error> {
    let meta = required!(run, "metadata");
    let occurrence = meta.field("cron_occurrence")?;
    if !occurrence.is_object() || occurrence.size()? != 3 || plan.is_null() {
        return Ok(false);
    }
    for key in ["job_id", "employee_id", "scheduled_for"] {
        if occurrence.field(key)?.string().is_none_or(str::is_empty) {
            return Ok(false);
        }
    }
    if !required!(plan, "metadata")
        .field("source")?
        .equals("employee_cron")?
    {
        return Ok(false);
    }
    let nodes = required!(plan, "nodes");
    if nodes.size()? != 1 {
        return Ok(false);
    }
    let steps = required!(run, "steps");
    if steps.size()? != 1 {
        return Ok(false);
    }
    let original = meta.field("runtime_context")?;
    if !incoming.is_object() || !original.is_object() {
        return Ok(false);
    }
    let owner = required!(run, "user_id");
    let Some((series, key, user)) = identify(&occurrence, &original, &owner)? else {
        return Ok(false);
    };
    if !original.field("source")?.equals("employee_cron")?
        || !owner.matches_id(&user)?
        || !original.field("task_id")?.matches_id(&series)?
        || !meta
            .field("task_context")?
            .field("task_id")?
            .matches_id(&series)?
    {
        return Ok(false);
    }
    let plan_id = required!(plan, "plan_id");
    if !plan_id.matches_id(&format!("employee-cron-{key}"))?
        || required!(run, "plan_id").different(&plan_id)?
        || !original.field("turn_id")?.matches_id(&key)?
        || !original.field("idempotency_key")?.matches_id(&key)?
    {
        return Ok(false);
    }
    let (Some(node), Some(step)) = (nodes.zero()?, steps.zero()?) else {
        return Ok(false);
    };
    let params = required!(node, "params");
    let mut bound = true;
    let mut empty = true;
    for field in ["conversation_id", "session_id"] {
        let (saved, live) = (original.field(field)?, incoming.field(field)?);
        bound &= saved.matches_id(&series)? && live.matches_id(&series)?;
        empty &= !saved.truthy()? && !live.truthy()?;
    }
    if !bound && !empty {
        return Ok(false);
    }
    let digest = fingerprint(&params)?;
    Ok((bound
        || meta
            .field("management_cron_dispatch")?
            .matches_id(&digest)?)
        && required!(node, "node_id").equals("employee")?
        && required!(node, "tool_id").equals("employee")?
        && required!(node, "action").equals("execute")?
        && params
            .field("employee_id")?
            .same(&occurrence.field("employee_id")?)?
        && required!(step, "node_id").equals("employee")?
        && same_call(&node, &step)?
        && meta
            .field("task_request_fingerprint")?
            .matches_id(&digest)?)
}

#[cfg(feature = "python")]
mod host {
    use pyo3::prelude::*;
    type Obj<'p> = Bound<'p, PyAny>;

    #[pyfunction]
    fn employee_cron_correlation<'p>(
        run: &Obj<'p>,
        context: &Obj<'p>,
        plan: &Obj<'p>,
        identity: &Obj<'p>,
        digest: &Obj<'p>,
    ) -> PyResult<bool> {
        super::correlated(
            run,
            context,
            plan,
            |occ, original, owner| identity.call1((occ, original, owner))?.extract(),
            |params| digest.call1((params,))?.extract(),
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(super::employee_cron_dates, m)?)?;
        m.add_function(wrap_pyfunction!(employee_cron_correlation, m)?)
    }
}
#[cfg(feature = "python")]
pub(crate) use host::register;
