//! Like Codex state::try_claim_stage1_job, separate exhausted, delayed and
//! runnable work. An XCAGI checkpoint never renews a spent attempt on new input.
use crate::verification::{child, flag, text, Row};
use pyo3::{
    prelude::*,
    types::{PyDict, PyFloat, PyInt, PyList, PyString, PyTuple},
};

type Value<'py> = Bound<'py, PyAny>;

// A shape mismatch is a validation verdict, never a Python cast exception.
macro_rules! require {
    ($value:expr,$kind:ty,$invalid:expr) => {
        match $value.cast::<$kind>() {
            Ok(row) => row,
            Err(_) => return Ok($invalid),
        }
    };
}

#[pyfunction]
pub(crate) fn valid_recovery_time(value: &Value<'_>) -> PyResult<bool> {
    // A JSON integer may exceed the largest finite double. Compare before casting.
    Ok(
        (value.is_exact_instance_of::<PyInt>() || value.is_exact_instance_of::<PyFloat>())
            && value.ge(0)?
            && value.le(f64::MAX)?,
    )
}

// Missing fields have legacy defaults. Explicit nulls do not, unless specified.
type Predicate = fn(&Value<'_>) -> PyResult<bool>;
fn optional(row: &Row<'_>, key: &str, test: Predicate) -> PyResult<bool> {
    row.get_item(key)?.as_ref().map_or(Ok(true), test)
}

fn dictionary(v: &Value<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyDict>())
}
fn string(v: &Value<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>())
}
fn nonblank(v: &Value<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>()
        && v.call_method0(pyo3::intern!(v.py(), "strip"))?
            .is_truthy()?)
}

// Request indexes permit legacy empty keys, but metered calls require an ID.
fn table(row: &Row<'_>, field: &str, check: fn(&Row<'_>) -> PyResult<bool>) -> PyResult<bool> {
    let Some(value) = row.get_item(field)? else {
        return Ok(true);
    };
    for (key, entry) in require!(value, PyDict, false) {
        if (field != "runtime_requests" && !key.is_truthy()?)
            || !check(require!(entry, PyDict, false))?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

fn records(v: &Value<'_>, history: bool) -> PyResult<bool> {
    for entry in require!(v, PyList, false) {
        let row = require!(entry, PyDict, false);
        if history && !string(&dict_field!(row, "role"))? {
            return Ok(false);
        }
    }
    Ok(true)
}

// None rejects the checkpoint, "" denotes an unbatched review. A completed
// batch set requires only deterministic merge, even with zero slots left.
#[pyfunction]
fn review_progress(job: &Value<'_>) -> PyResult<Option<String>> {
    let job = require!(job, PyDict, None);
    if !optional(job, "progress", dictionary)? {
        return Ok(None);
    }
    let saved = dict_field!(job, "batch_checkpoint");
    if saved.is_none() {
        return Ok(Some(String::new()));
    }
    let checkpoint = require!(saved, PyDict, None);
    let count = dict_field!(checkpoint, "batch_count");
    let reports = dict_field!(checkpoint, "reports");
    let items = require!(reports, PyList, None);
    if !count.is_exact_instance_of::<PyInt>() || count.le(0)? || count.lt(items.len())? {
        return Ok(None);
    }
    for (i, item) in items.iter().enumerate() {
        let row = require!(item, PyDict, None);
        let Some(report) = child(row, "report")? else {
            return Ok(None);
        };
        if !text(row, "batch_id", &format!("batch-{i}"))?
            || !(text(&report, "status", "verified")? || text(&report, "status", "needs_work")?)
        {
            return Ok(None);
        }
    }
    Ok(Some(if count.eq(items.len())? {
        "complete".into()
    } else {
        format!("batch-{}", items.len())
    }))
}

fn schedule(job: &Value<'_>) -> PyResult<Option<String>> {
    let Some(batch) = review_progress(job)? else {
        return Ok(None);
    };
    let row = job.cast::<PyDict>()?;
    let n = dict_field!(row, "attempts");
    let valid = string(&dict_field!(row, "state"))?
        && n.is_exact_instance_of::<PyInt>()
        && n.ge(1)?
        && n.le(ATTEMPT_LIMIT)?
        && valid_recovery_time(&dict_field!(row, "next_attempt_at"))?;
    Ok(valid.then_some(batch))
}

#[pyfunction]
fn valid_schedule(job: &Value<'_>) -> PyResult<bool> {
    Ok(schedule(job)?.is_some())
}

#[pyfunction]
fn readable_review_inputs(metadata: &Row<'_>) -> PyResult<bool> {
    let context = |v: &Value<'_>| Ok(v.is_none() || dictionary(v)?);
    Ok(optional(metadata, "runtime_context", context)?
        && optional(metadata, "_xiaox_input_data", context)?
        && table(metadata, "runtime_requests", |_| Ok(true))?
        && optional(metadata, "_xiaox_queued_request", dictionary)?
        && optional(metadata, "_xiaox_history", |v| {
            Ok(v.is_none() || records(v, true)?)
        })?)
}

#[pyfunction]
fn readable_review_budget(metadata: &Row<'_>) -> PyResult<bool> {
    let clock = |v: &Value<'_>| Ok(v.is_none() || valid_recovery_time(v)?);
    if !optional(metadata, "runtime_config", |v| {
        optional(
            require!(v, PyDict, false),
            "max_active_seconds",
            valid_recovery_time,
        )
    })? || !optional(metadata, "verification_budget", |v| {
        optional(require!(v, PyDict, false), "seconds", valid_recovery_time)
    })? || !optional(metadata, "active_started_at", clock)?
        || !optional(metadata, "deadline_at", clock)?
        || !optional(metadata, "active_seconds", clock)?
        || !optional(metadata, "active_reserved_seconds", clock)?
    {
        return Ok(false);
    }
    let active = dict_field!(metadata, "active_budget");
    if active.is_none() {
        return Ok(true);
    }
    let row = require!(active, PyDict, false);
    Ok(dict_field!(row, "measured").is_instance_of::<PyList>()
        && dictionary(&dict_field!(row, "unconfirmed"))?
        && optional(row, "legacy_unresolved", dictionary)?
        && valid_recovery_time(&dict_field!(row, "initial_seconds"))?
        && valid_recovery_time(&dict_field!(row, "limit"))?
        && valid_recovery_time(&dict_field!(row, "verification_seconds"))?)
}

#[pyfunction]
fn readable_review_receipts(metadata: &Value<'_>) -> PyResult<bool> {
    let data = require!(metadata, PyDict, false);
    let call = |row: &Row<'_>| {
        Ok(nonblank(&dict_field!(row, "child_task_id"))? && optional(row, "created_at", string)?)
    };
    let settled = |row: &Row<'_>| {
        Ok(matches!(
            dict_field!(row, "state").extract::<&str>(),
            Ok("completed" | "failed" | "cancelled")
        ))
    };
    Ok(optional(data, "close_reason", string)?
        && readable_review_budget(data)?
        && table(data, "calls", call)?
        && table(data, "model_requests", settled)?)
}

#[pyfunction]
fn readable_review_source(run: &Value<'_>) -> PyResult<bool> {
    let meta = run.getattr("metadata")?.cast_into::<PyDict>()?;
    if !readable_review_inputs(&meta)? {
        return Ok(false);
    }
    let output = run.getattr("final_output")?;
    let out = require!(output, PyDict, false);
    if let Some(value) = out.get_item("xiaox_result")? {
        let r = require!(value, PyDict, false);
        if !optional(r, "business_receipts", |v| records(v, false))?
            || !optional(r, "pending_model_checkpoint", nonblank)?
        {
            return Ok(false);
        }
    }
    readable_review_receipts(&dict_field!(&meta, "xiaox_runtime"))
}

#[pyfunction(signature=(metadata,*keys))]
fn malformed_goal_checkpoint(metadata: &Value<'_>, keys: &Bound<'_, PyTuple>) -> PyResult<bool> {
    let meta = require!(metadata, PyDict, true);
    let mut present = false;
    for key in keys {
        let Some(value) = meta.get_item(key)?.filter(|v| !v.is_none()) else {
            continue;
        };
        let row = require!(value, PyDict, true);
        if !row.is_empty() {
            present = true;
            if !string(&dict_field!(row, "state"))?
                || !optional(row, "observed_at", valid_recovery_time)?
                || !optional(row, "started_at", valid_recovery_time)?
            {
                return Ok(true);
            }
        }
    }
    let lease = |value: &Value<'_>| {
        let runtime = require!(value, PyDict, false);
        Ok(optional(runtime, "expires_at", valid_recovery_time)?
            && readable_review_budget(runtime)?)
    };
    Ok(present && !(optional(meta, "xiaox_runtime", lease)? && readable_review_inputs(meta)?))
}

// Bind optional hierarchy only when present. Null and absent are distinct.
#[pyfunction]
pub(crate) fn review_input_identity<'py>(source: &Row<'py>) -> PyResult<Row<'py>> {
    let identity = PyDict::new(source.py());
    for key in ["goal_digest", "evidence_digest", "response_digest"] {
        identity.set_item(key, source.get_item(key)?)?;
    }
    if let Some(tree) = source.get_item("hierarchy_digest")? {
        identity.set_item("hierarchy_digest", tree)?;
    }
    Ok(identity)
}

#[pyfunction]
fn review_response_matches(
    progress: &Row<'_>,
    identity: &Row<'_>,
    version: &Value<'_>,
    digest: &Value<'_>,
) -> PyResult<bool> {
    let Some(response) = child(progress, "response")? else {
        return Ok(false);
    };
    Ok(text(progress, "state", "response_received")?
        && dict_field!(progress, "verifier_version").eq(version)?
        && dict_field!(progress, "input").eq(identity)?
        && dict_field!(progress, "response_digest").eq(digest.call1((response,))?)?)
}

// Supplied by the host for each observation. Never cache a prior budget or lease.
type Policy<'py> = (Value<'py>, Value<'py>, Value<'py>);
type Decision = (&'static str, &'static str);
pub(crate) const ATTEMPT_LIMIT: u8 = 3;
const EXHAUSTED: Decision = ("blocked", "goal_verification_budget_exhausted");

fn spent(runtime: &Row<'_>, reserve: &Value<'_>) -> PyResult<bool> {
    Ok(dict_field!(runtime, "verification_budget").is_truthy()?
        && reserve.call1((runtime,))?.get_item(0)?.le(0)?)
}

fn replayable(
    job: &Row<'_>,
    runtime: &Row<'_>,
    policy: &Policy<'_>,
    batch: Option<&str>,
) -> PyResult<bool> {
    let (version, digest, _) = policy;
    let Some(batch) = batch else { return Ok(false) };
    if batch == "complete" {
        return Ok(true);
    }
    if let Some(progress) = child(job, "progress")? {
        if review_response_matches(&progress, &review_input_identity(job)?, version, digest)?
            && (batch.is_empty() || text(&progress, "batch_id", batch)?)
        {
            return Ok(true);
        }
    }
    let Some(calls) = child(runtime, "model_requests")? else {
        return Ok(false);
    };
    crate::goal_admission::settled_review_available(job, &calls, batch, version, digest)
}

// Codex ext/goal::restore_after_resume re-reads current authorization before
// continuation. Even an otherwise eligible XCAGI task may only replay a paid
// response once its original allocation is spent.
#[pyfunction]
pub(crate) fn review_recovery(
    job: &Value<'_>,
    meta: &Row<'_>,
    runtime: &Value<'_>,
    status: &str,
    policy: Policy<'_>,
    compensate: bool,
    now: Option<f64>,
) -> PyResult<bool> {
    let Some(batch) = schedule(job)? else {
        return Ok(false);
    };
    let row = job.cast::<PyDict>()?;
    let (version, _, reserve) = &policy;
    if !readable_review_inputs(meta)?
        || !readable_review_receipts(runtime)?
        || !dict_field!(row, "version").eq(version)?
    {
        return Ok(false);
    }
    let runtime = runtime.cast::<PyDict>()?;
    let eligible = if compensate {
        let Some(report) = child(meta, "runtime_goal_verification")? else {
            return Ok(false);
        };
        text(row, "state", "needs_work")?
            && dict_field!(&report, "verifier_version").eq(version)?
            && text(&report, "status", "needs_work")?
            && flag(&report, "accepted", false)?
            && child(&report, "review")?.is_some()
            && status != "waiting_user"
    } else {
        (text(row, "state", "pending")? || text(row, "state", "running")?)
            && dict_field!(row, "attempts").lt(ATTEMPT_LIMIT)?
            && (!spent(runtime, reserve)? || replayable(row, runtime, &policy, Some(&batch))?)
            && !matches!(now, Some(t) if dict_field!(row, "next_attempt_at").extract::<f64>()? > t)
    };
    Ok(eligible
        && !dict_field!(runtime, "model_reconciliation_required").is_truthy()?
        && !dict_field!(meta, "non_retryable").is_truthy()?
        && !crate::task::TERMINAL.contains(&status)
        && !matches!(status, "paused" | "completed")
        && string(&dict_field!(row, "output"))?
        && (!compensate || !spent(runtime, reserve)?))
}

#[pyfunction(signature=(job,runtime,policy,report=None,*,cancelled=false,awaiting=false,fatal=false))]
fn review_outcome(
    job: &Row<'_>,
    runtime: &Row<'_>,
    policy: Policy<'_>,
    report: Option<&Row<'_>>,
    cancelled: bool,
    awaiting: bool,
    fatal: bool,
) -> PyResult<Decision> {
    if cancelled {
        return Ok(("cancelled", ""));
    }
    let recoverable = if let Some(report) = report {
        if text(report, "status", "verified")? {
            return Ok(("verified", ""));
        }
        if text(report, "status", "needs_work")? {
            return Ok(if spent(runtime, &policy.2)? {
                EXHAUSTED
            } else {
                ("needs_work", "")
            });
        }
        matches!(
            dict_field!(report, "error_code").extract::<&str>(),
            Ok("goal_verification_timeout"
                | "goal_verification_interrupted"
                | "goal_verification_transport_error")
        )
    } else {
        !fatal
    };
    let attempts = dict_field!(job, "attempts");
    let limit = attempts.is_truthy()?
        && job
            .py()
            .get_type::<PyInt>()
            .call1((attempts,))?
            .ge(ATTEMPT_LIMIT)?;
    if awaiting && !limit {
        return Ok(("pending", ""));
    }
    let exhausted = limit
        || (spent(runtime, &policy.2)?
            && !replayable(
                job,
                runtime,
                &policy,
                review_progress(job.as_any())?.as_deref(),
            )?);
    Ok(match (recoverable, exhausted) {
        (true, false) => ("pending", ""),
        (true, true) => EXHAUSTED,
        _ => ("blocked", ""),
    })
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(valid_recovery_time, m)?)?;
    m.add_function(wrap_pyfunction!(review_progress, m)?)?;
    m.add_function(wrap_pyfunction!(valid_schedule, m)?)?;
    m.add_function(wrap_pyfunction!(readable_review_inputs, m)?)?;
    m.add_function(wrap_pyfunction!(readable_review_budget, m)?)?;
    m.add_function(wrap_pyfunction!(readable_review_receipts, m)?)?;
    m.add_function(wrap_pyfunction!(readable_review_source, m)?)?;
    m.add_function(wrap_pyfunction!(malformed_goal_checkpoint, m)?)?;
    m.add_function(wrap_pyfunction!(review_input_identity, m)?)?;
    m.add_function(wrap_pyfunction!(review_response_matches, m)?)?;
    m.add_function(wrap_pyfunction!(review_recovery, m)?)?;
    m.add_function(wrap_pyfunction!(review_outcome, m)?)?;
    Ok(())
}
