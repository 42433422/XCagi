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

pub const RESERVED: &str = "session_id user_id tenant_id workspace_root _runtime_context
    runtime_context _actor_authorization _mod_authorization run_id agent_run_id task_id turn_id
    idempotency_key cron_job_id trigger";

// Codex state/runtime/memories.rs::try_claim_stage1_job checks the original
// watermark under lock. Only a strictly newer slot may replace settled work.
// None requires a conflict response, never a replay with a different payload.
pub fn advance<E>(
    locked: bool,
    same_instant: bool,
    changed: bool,
    newer: impl FnOnce() -> Result<bool, E>,
    state: impl FnOnce() -> Result<String, E>,
) -> Result<Option<bool>, E> {
    if same_instant && changed {
        return Ok(None);
    }
    if locked && !newer()? {
        return Ok(Some(false));
    }
    let status = state()?;
    use crate::task::TERMINAL;
    Ok(Some(
        status == "completed" || TERMINAL.contains(&status.as_str()),
    ))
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
    use crate::{context::View, memory_graph::object, schema::clone_contract, verification::Row};
    use pyo3::{intern, prelude::*, types::PyDict};
    type Obj<'p> = Bound<'p, PyAny>;

    #[pyfunction]
    fn employee_cron_advance<'p>(
        original: &Obj<'p>,
        candidate: &Obj<'p>,
        automatic: bool,
        locked: bool,
        parse: &Obj<'p>,
        classify: &Obj<'p>,
    ) -> PyResult<Option<bool>> {
        Ok(employee_cron_decision(original, candidate, automatic, locked, parse, classify)?.0)
    }

    // A replay needs the same evidence that stopped advancement. Return it to
    // the caller without keeping it across a SQL transaction or lock boundary.
    #[pyfunction]
    fn employee_cron_decision<'p>(
        original: &Obj<'p>,
        candidate: &Obj<'p>,
        automatic: bool,
        locked: bool,
        parse: &Obj<'p>,
        classify: &Obj<'p>,
    ) -> PyResult<(Option<bool>, Option<Obj<'p>>)> {
        let py = original.py();
        let metadata = intern!(py, "metadata");
        let (before, after) = (original.getattr(metadata)?, candidate.getattr(metadata)?);
        let cron = intern!(py, "cron_occurrence");
        let time = intern!(py, "scheduled_for");
        let slot = |m: &Obj<'p>| m.get_item(cron)?.get_item(time);
        let (a, b) = (slot(&before)?, slot(&after)?);
        if automatic && a.eq(&b)? {
            return Ok((Some(false), None));
        }
        let (a, b) = (parse.call1((a,))?, parse.call1((b,))?);
        let same = a.eq(&b)?;
        let fingerprint = "task_request_fingerprint";
        let mut state = None;
        let verdict = super::advance(
            locked,
            same,
            same && before.field(fingerprint)?.ne(after.field(fingerprint)?)?,
            || a.lt(&b),
            || state.insert(classify.call1((original,))?).extract(),
        )?;
        Ok((verdict, state))
    }

    // The series and key are host digests of the original tenant and UTC slot.
    // Keep the task payload separate from all actor, session and replay fields.
    #[pyfunction]
    fn employee_cron_request<'p>(
        job: &Obj<'p>,
        task: &Obj<'p>,
        payload: &Obj<'p>,
        context: &Row<'p>,
        binding: (&str, &str, &str),
        platform: &Obj<'p>,
    ) -> PyResult<(Row<'p>, Row<'p>, Row<'p>, bool)> {
        let py = job.py();
        let (series, slot, key) = binding;
        let employee = job.getattr(intern!(py, "employee_id"))?;
        let occurrence = object!(py; job_id:job.getattr(intern!(py,"job_id"))?, employee_id:&employee, scheduled_for:slot);
        let ctx = context.copy()?;
        let fields = object!(py; source:"employee_cron", task_type:"employee", task_id:series,
            task_attempt:1, conversation_id:series, session_id:series, turn_id:key, idempotency_key:key);
        ctx.update(fields.as_mapping())?;
        let input = clone_contract(payload)?.cast_into::<PyDict>()?;
        for field in super::RESERVED.split_ascii_whitespace() {
            if input.is_empty() {
                break;
            }
            if input.contains(field)? {
                input.del_item(field)?;
            }
        }
        let managed = platform.call1((&employee, &ctx))?.is_truthy()?;
        if managed {
            ctx.del_item("session_id")?;
            ctx.del_item("conversation_id")?;
        }
        let params = object!(py; employee_id:employee, task:task, input:input);
        Ok((occurrence, ctx, params, managed))
    }

    #[pyfunction]
    fn employee_cron_receipt<'p>(
        run: &Obj<'p>,
        state: &Bound<'p, pyo3::types::PyString>,
        dimensions: &Obj<'p>,
        replay: bool,
    ) -> PyResult<Row<'p>> {
        let py = run.py();
        let label = state.to_str()?;
        let id = run.getattr(intern!(py, "run_id"))?;
        let meta = run.getattr(intern!(py, "metadata"))?;
        Ok(
            object!(py; success:label == "completed", execution_state:state, run_id:&id, agent_run_id:&id,
            task_id:meta.field("task_context")?.field("task_id")?,
            scheduled_for:meta.field("cron_occurrence")?.field("scheduled_for")?,
            state_dimensions:dimensions, deduplicated:replay, retryable:false,
            requires_reconciliation:label == "unknown",
            final_output:clone_contract(&run.getattr(intern!(py,"final_output"))?)?),
        )
    }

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

    #[pyfunction]
    fn employee_cron_registration<'p>(
        record: &Row<'p>,
        enabled: bool,
        window: Option<&str>,
    ) -> PyResult<Row<'p>> {
        let py = record.py();
        let status = match window {
            Some(active) if enabled => active,
            _ if dict_field!(record, "enabled").is_true() => "confirmation_required",
            _ => "disabled",
        };
        Ok(object!(py; registration_enabled:enabled,
            notify_on_execution_failure:enabled && dict_field!(record,"failure_notice_grant").is_truthy()?,
            notify_on_result_ready:enabled && dict_field!(record,"result_notice_grant").is_truthy()?,
            effective_start:record.get_item("effective_start")?, effective_end:record.get_item("effective_end")?,
            registration_status:status))
    }

    type Evidence<'p> = (Option<Row<'p>>, Row<'p>, Row<'p>, Obj<'p>, Obj<'p>);

    // Codex thread_enrichment overlays the live status on the returned snapshot.
    // Here only scoped SQL evidence can replace local counters. A legacy display
    // must never change the registration used to authorize admission history.
    #[pyfunction(signature=(job,enabled,evidence=None))]
    fn employee_cron_view<'p>(
        job: &Obj<'p>,
        enabled: bool,
        evidence: Option<Evidence<'p>>,
    ) -> PyResult<Row<'p>> {
        use crate::runtime_receipts::attr;
        let py = job.py();
        let iso = |value: Obj<'p>| {
            if value.is_truthy()? {
                value.call_method0(intern!(py, "isoformat"))
            } else {
                Ok(value.null())
            }
        };
        let mut next = attr!(job, "next_run_at");
        let mut last = attr!(job, "last_run_at");
        let retry = attr!(job, "next_retry_at");
        let mut status = attr!(job, "last_status");
        let pending = attr!(job, "pending_execution")
            .cast_into::<PyDict>()?
            .copy()?;
        let mut counts = None;
        let mut overlay = None;
        if let Some((original, registration, stats, parse, waiting)) = evidence {
            let details = registration.copy()?;
            let result = original.map(|r| r.copy()).transpose()?;
            let prior = if let Some(receipt) = &result {
                let required = receipt
                    .call_method1("pop", ("requires_explicit_registration", false))?
                    .is_truthy()?;
                let at = stats.as_any().get_item("last_run_at")?;
                if at.is_truthy()? {
                    last = parse.call1((at,))?;
                }
                counts = Some(stats);
                status = if receipt.as_any().get_item("success")?.is_truthy()? {
                    intern!(py, "success").clone().into_any()
                } else {
                    receipt.as_any().get_item("execution_state")?
                };
                pending.clear();
                if waiting.call1((receipt,))?.is_truthy()? {
                    for field in ["execution_state", "run_id", "agent_run_id", "task_id"] {
                        pending.set_item(field, receipt.as_any().get_item(field)?.str()?)?;
                    }
                    next = next.null();
                }
                Some(required)
            } else {
                None
            };
            let (displayed, required, confirm) = crate::schedule::employee_cron_enrollment(
                attr!(job, "enabled").is_truthy()?,
                attr!(job, "monthdays").is_truthy()?,
                prior,
                dict_field!(&details, "registration_enabled").extract()?,
            );
            if confirm {
                details.set_item("registration_status", "confirmation_required")?;
            }
            details.set_item("registration_required", required)?;
            details.set_item("registration_enabled", displayed)?;
            if let Some(receipt) = result {
                details.set_item("result", receipt)?;
            }
            overlay = Some(details);
        }
        let count = |key: &str| match &counts {
            Some(stats) => stats.as_any().get_item(key),
            None => job.getattr(key),
        };
        let running = attr!(job, "running");
        let state = crate::employee::employee_cron_state(
            enabled,
            running.is_truthy()?,
            !pending.is_empty(),
            status.extract()?,
            !retry.is_none(),
            next.is_truthy()?,
        );
        let (next, retry) = (iso(next)?, iso(retry)?);
        let id = attr!(job, "job_id");
        let row = object!(py; job_id:&id, id:&id, employee_id:attr!(job,"employee_id"), task:attr!(job,"task"),
            schedule:attr!(job,"schedule"),hour:attr!(job,"hour"),minute:attr!(job,"minute"),timezone:attr!(job,"timezone"));
        row.update(
            job.call_method0("calendar_fields")?
                .cast::<PyDict>()?
                .as_mapping(),
        )?;
        let list = py.get_type::<pyo3::types::PyList>();
        let progress = object!(py; enabled:enabled,running:running,state:state,next_run_at:&next,next_run_time:&next,
            last_run_at:iso(last)?,last_status:&status,last_error:attr!(job,"last_error"),last_duration_ms:attr!(job,"last_duration_ms"),
            runs_total:count("runs_total")?,success_count:count("success_count")?,failure_count:count("failure_count")?,
            max_retries:attr!(job,"max_retries"),execution_retry_policy:"canonical_agent_run_only",admission_recheck_policy:"bounded_backoff",
            retry_count:attr!(job,"retry_count"),next_retry_at:&retry,admission_retry_at:&retry,pending_execution:pending,
            source:attr!(job,"source"),depends_on:list.call1((attr!(job,"depends_on"),))?,
            schedule_depends_on:list.call1((attr!(job,"schedule_depends_on"),))?);
        row.update(progress.as_mapping())?;
        if let Some(details) = overlay {
            row.update(details.as_mapping())?;
        }
        Ok(row)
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
            employee_cron_registration, employee_cron_view,
            employee_cron_request, employee_cron_receipt, employee_cron_advance, employee_cron_decision,
        )
    }
}
#[cfg(feature = "python")]
pub(crate) use host::register;
