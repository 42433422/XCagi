//! Codex ext/goal re-reads live state on resume. XCAGI also binds review
//! attempts to the original response, evidence, route and optional hierarchy.
use crate::permission::execution_scope_matches;
use crate::review_schedule::{review_input_identity, review_recovery, ATTEMPT_LIMIT};
use crate::verification::{flag, text, Row};
use pyo3::{
    exceptions::{PyKeyError, PyTypeError, PyValueError},
    intern,
    prelude::*,
    types::{PyDict, PyString},
};

type Value<'py> = Bound<'py, PyAny>;
type Policy<'py> = (Value<'py>, Value<'py>, Value<'py>);
type Checks<'py> = (Value<'py>, Value<'py>, Value<'py>, Value<'py>);

#[pyfunction]
fn goal_report_intact(report: &Row<'_>, digest: &Value<'_>) -> PyResult<bool> {
    let data = report.copy()?;
    let expected = data.call_method1("pop", ("report_digest", data.py().None()))?;
    expected.eq(digest.call1((data,))?)
}

// None is an invalid verdict, false is a valid verdict on a different input.
#[pyfunction]
fn goal_report_matches(
    job: &Row<'_>,
    report: &Row<'_>,
    version: &Value<'_>,
    digest: &Value<'_>,
) -> PyResult<Option<bool>> {
    if !dict_field!(report, "verifier_version").eq(version)?
        || !goal_report_intact(report, digest)?
        || !flag(report, "accepted", text(report, "status", "verified")?)?
    {
        return Ok(None);
    }
    Ok(Some(
        review_input_identity(report)?.eq(review_input_identity(job)?)?,
    ))
}

#[pyfunction]
fn verified_goal_receipt(
    job: &Value<'_>,
    metadata: &Row<'_>,
    report: &Row<'_>,
    output: &Value<'_>,
    version: &Value<'_>,
    current: &Value<'_>,
) -> PyResult<bool> {
    let Ok(job) = job.cast::<PyDict>() else {
        return Ok(false);
    };
    Ok(text(job, "state", "verified")?
        && output.is_instance_of::<PyString>()
        && dict_field!(job, "output").eq(output)?
        && dict_field!(report, "verifier_version").eq(version)?
        && dict_field!(job, "report_digest").eq(dict_field!(report, "report_digest"))?
        && metadata
            .get_item("calls")?
            .is_none_or(|v| v.is_instance_of::<PyDict>())
        && execution_scope_matches(job, current.call0()?.cast()?)?)
}

#[pyfunction]
fn goal_review_active(
    job: &Row<'_>,
    job_id: &Value<'_>,
    generation: &Value<'_>,
    status: Option<&str>,
) -> PyResult<bool> {
    Ok(dict_field!(job, "job_id").eq(job_id)?
        && dict_field!(job, "generation").eq(generation)?
        && text(job, "state", "running")?
        && status.is_none_or(|s| {
            !crate::task::TERMINAL.contains(&s) && !matches!(s, "paused" | "completed")
        }))
}

// A correction may use settled failures and verified effects, never an
// unresolved write. Keep the host's original receipt verifiers in order.
#[pyfunction]
fn goal_recovery(
    run: &Value<'_>,
    rows: &Value<'_>,
    key: &str,
    policy: Policy<'_>,
    snapshot: &Value<'_>,
    now: Option<f64>,
    checks: Option<Checks<'_>>,
) -> PyResult<bool> {
    let py = run.py();
    let meta = run
        .getattr(intern!(py, "metadata"))?
        .cast_into::<PyDict>()?;
    let Some(job) = crate::verification::child(&meta, key)? else {
        return Ok(false);
    };
    let runtime = dict_field!(&meta, "xiaox_runtime");
    let runtime = if runtime.is_truthy()? {
        runtime
    } else {
        PyDict::new(py).into_any()
    };
    let status = run.getattr(intern!(py, "status"))?;
    let digest = policy.1.clone();
    if !review_recovery(
        &job,
        &meta,
        &runtime,
        status.extract()?,
        policy,
        checks.is_some(),
        now,
    )? {
        return Ok(false);
    }
    let id = dict_field!(&job, "job_id");
    if let Some((state, verified, settled, _)) = &checks {
        for row in rows.try_iter()? {
            let row = row?;
            let value = state.call1((&row,))?;
            if !matches!(value.extract::<&str>()?, "missing" | "skipped")
                && !verified.call1((&row,))?.is_truthy()?
                && !settled.call1((&row,))?.is_truthy()?
            {
                return Ok(false);
            }
        }
    } else if !id.is_instance_of::<PyString>() {
        return Ok(false);
    }
    // Only damages to the original snapshot are inconclusive here. Metering
    // and receipt checks above, and operational failures, must still propagate.
    let validate = || -> PyResult<bool> {
        let (identity, evidence): (Row<'_>, Value<'_>) = snapshot
            .call1((run, rows, job.as_any().get_item("output")?))?
            .extract()?;
        if !id.eq(identity.as_any().get_item("job_id")?)? {
            return Ok(false);
        }
        let Some((_, _, _, review)) = &checks else {
            return Ok(true);
        };
        let report = dict_field!(&meta, "runtime_goal_verification").cast_into::<PyDict>()?;
        if !dict_field!(&job, "report_digest").eq(dict_field!(&report, "report_digest"))?
            || !goal_report_intact(&report, &digest)?
        {
            return Ok(false);
        }
        let original = review_input_identity(&job)?;
        Ok(review_input_identity(&report)?.eq(&original)?
            && original.eq(review_input_identity(&identity)?)?
            && review.call1((run, &job, report, evidence))?.is_truthy()?)
    };
    match validate() {
        Err(e)
            if e.is_instance_of::<PyKeyError>(py)
                || e.is_instance_of::<PyTypeError>(py)
                || e.is_instance_of::<PyValueError>(py) =>
        {
            Ok(false)
        }
        result => result,
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("REVIEW_ATTEMPT_LIMIT", ATTEMPT_LIMIT)?;
    m.add_function(wrap_pyfunction!(goal_report_intact, m)?)?;
    m.add_function(wrap_pyfunction!(goal_report_matches, m)?)?;
    m.add_function(wrap_pyfunction!(verified_goal_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(goal_review_active, m)?)?;
    m.add_function(wrap_pyfunction!(goal_recovery, m)?)
}
