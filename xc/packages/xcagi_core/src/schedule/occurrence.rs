//! Like Codex QueueService::start, bind the original queued input, not a
//! caller-supplied source. XCAGI also verifies the series, turn and frozen call.
pub mod registration;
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

/// None means unreadable evidence. Only a confirmed withdrawal may clear
/// a pending result. Without a locked registration this checks admission only.
pub fn notice_grant<V: crate::context::Meter + crate::outcomes::Receipt>(
    grant: &V,
    result_ready: bool,
    saved: Option<&V>,
) -> Result<Option<bool>, V::Error> {
    let token = grant.field("grant")?;
    if !token.nonblank()? || !grant.field("registration_generation")?.nonblank()? {
        return Ok(None);
    }
    let Some(row) = saved else {
        return Ok(Some(true));
    };
    let enabled = row.field("enabled")?;
    if !enabled.is_true() {
        return Ok(enabled.is_false().then_some(false));
    }
    let key = if result_ready {
        "result_notice_grant"
    } else {
        "failure_notice_grant"
    };
    let Some(current) = row.get(key)? else {
        return Ok(Some(false));
    };
    if !current.nonblank()? {
        return Ok(None);
    }
    if !current.same(&token)? {
        return Ok(Some(false));
    }
    Ok(row
        .field("context")?
        .field("_actor_authorization")?
        .is_object()
        .then_some(true))
}

const COMPLETED: [&str; 2] = ["completed", "succeeded"];

// An unknown or mismatched management receipt can be reviewed, never certified.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn employee_notice_outcome(state: Option<&str>, status: Option<&str>) -> Option<&'static str> {
    match (state?, status?) {
        (s, "completed") if COMPLETED.contains(&s) => Some("completed"),
        ("failed", "failed") => Some("failed"),
        _ => None,
    }
}

/// Codex notify_parent_of_terminal_turn additionally needs XCAGI's settled
/// execution lease, effects and independent verification before delivery.
pub fn notice_event<V: crate::dimensions::RunData + crate::context::Meter>(
    queue: &V,
    status: &V,
    result_state: &V,
    result_ready: bool,
    verification: &V,
    effects: &V,
) -> Result<Option<&'static str>, V::Error> {
    let expected = if result_ready { "completed" } else { "failed" };
    if !status.equals(expected)?
        || !result_state.equals(expected)?
        || (result_ready && !verification.equals("passed")?)
    {
        return Ok(None);
    }
    let state = queue.attr("state")?;
    if employee_notice_outcome(state.string(), status.string()) != Some(expected)
        || queue.attr("execution_count")?.count(1)?.is_none()
        || !queue.attr("finished_at")?.truthy()?
        || queue.attr("lease_owner")?.truthy()?
        || queue.attr("lease_expires_at")?.truthy()?
        || effects.truthy()?
    {
        return Ok(None);
    }
    Ok(Some(if result_ready {
        "employee_cron.result_ready"
    } else {
        "employee_cron.execution_failed"
    }))
}

#[cfg(feature = "python")]
mod host {
    use crate::context::View;
    use pyo3::{intern, prelude::*, types::PyDict};
    type Obj<'p> = Bound<'p, PyAny>;

    type Legacy<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>);

    // As in Codex agent/control/resume, compare the stored identity with
    // the original host record. This never authorizes a job or a new slot.
    #[pyfunction(signature=(record,job,legacy=None))]
    fn employee_cron_matches<'p>(
        record: &Obj<'p>,
        job: &Obj<'p>,
        legacy: Option<Legacy<'p>>,
    ) -> PyResult<bool> {
        if !record.is_object()
            || record
                .field("job_id")?
                .ne(job.getattr(intern!(job.py(), "job_id"))?)?
            || record
                .field("employee_id")?
                .ne(job.getattr(intern!(job.py(), "employee_id"))?)?
        {
            return Ok(false);
        }
        let Some((context, owner, saved, tenant)) = legacy else {
            return Ok(true);
        };
        if !context.is_object() || !owner.is_truthy()? || owner.ne(saved)? {
            return Ok(false);
        }
        for (key, expected) in [("user_id", owner), ("tenant_id", tenant)] {
            let value = context.field(key)?;
            let value = if value.is_truthy()? {
                value.str()?
            } else {
                intern!(context.py(), "").clone()
            };
            if value.as_any().ne(expected)? {
                return Ok(false);
            }
        }
        Ok(true)
    }

    // Only the already scoped SQL groups are counted. Unsettled executions
    // contribute to totals, never to the success or failure projection.
    #[pyfunction]
    fn employee_cron_stats<'p>(rows: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
        let py = rows.py();
        let result = PyDict::new(py);
        let mut total = 0i32.into_pyobject(py)?.into_any();
        let (mut success, mut failure) = (total.clone(), total.clone());
        let mut last = py.None().into_bound(py);
        for row in rows.try_iter()? {
            let row = row?;
            let state = row.get_item(0)?;
            let count = row.get_item(1)?;
            total = total.add(&count)?;
            state.hash()?;
            if let Some(name) = state.string() {
                if super::COMPLETED.contains(&name) {
                    success = success.add(&count)?;
                } else if crate::task::TERMINAL.contains(&name) {
                    failure = failure.add(&count)?;
                }
            }
            let at = row.get_item(2)?;
            if at.is_truthy()? && (last.is_none() || at.gt(&last)?) {
                last = at;
            }
        }
        result.set_item("runs_total", total)?;
        result.set_item("success_count", success)?;
        result.set_item("failure_count", failure)?;
        result.set_item("last_run_at", last)?;
        Ok(result)
    }

    #[pyfunction(signature=(grant,result_ready,saved=None))]
    fn employee_notice_grant<'p>(
        grant: &Obj<'p>,
        result_ready: bool,
        saved: Option<&Obj<'p>>,
    ) -> PyResult<Option<bool>> {
        super::notice_grant(grant, result_ready, saved)
    }
    #[pyfunction]
    fn employee_notice_event<'p>(
        queue: &Obj<'p>,
        status: &Obj<'p>,
        result_state: &Obj<'p>,
        result_ready: bool,
        verification: &Obj<'p>,
        effects: &Obj<'p>,
    ) -> PyResult<Option<&'static str>> {
        super::notice_event(
            queue,
            status,
            result_state,
            result_ready,
            verification,
            effects,
        )
    }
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
        super::registration::register(m)?;
        native_functions!(m; super::employee_cron_dates)?;
        let done = pyo3::types::PyTuple::new(m.py(), super::COMPLETED)?;
        m.add("EMPLOYEE_NOTICE_STATES", (done, ("failed", "unknown")))?;
        native_functions!(m;
            super::employee_notice_outcome, employee_notice_grant, employee_notice_event,
            employee_cron_correlation, employee_cron_matches, employee_cron_stats,
        )
    }
}
#[cfg(feature = "python")]
pub(crate) use host::register;
