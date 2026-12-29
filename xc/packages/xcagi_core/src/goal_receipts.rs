//! Codex ext/goal re-reads live state on resume. XCAGI also binds review
//! attempts to the original response, evidence, route and optional hierarchy.
use crate::{
    context::{Meter, View},
    outcomes::Receipt,
    review_schedule::{reviewable, same_input},
};

// An invalid verdict is distinct from an intact review for another input.
pub fn report_matches<V: Receipt>(
    job: &V,
    report: &V,
    version: &V,
    intact: impl FnOnce() -> Result<bool, V::Error>,
) -> Result<Option<bool>, V::Error> {
    if !report.field("verifier_version")?.same(version)? || !intact()? {
        return Ok(None);
    }
    let verified = report.field("status")?.string() == Some("verified");
    let consistent = if verified {
        report.yes("accepted")?
    } else {
        report.no("accepted")?
    };
    if !consistent {
        return Ok(None);
    }
    same_input(report, job).map(Some)
}

pub fn verified_receipt<V: View>(
    job: &V,
    metadata: &V,
    report: &V,
    output: &V,
    version: &V,
    scope: impl FnOnce() -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    Ok(job.field("state")?.string() == Some("verified")
        && output.is_string()
        && job.field("output")?.same(output)?
        && report.field("verifier_version")?.same(version)?
        && job
            .field("report_digest")?
            .same(&report.field("report_digest")?)?
        && metadata.get("calls")?.is_none_or(|v| v.is_object())
        && scope()?)
}

pub fn active<V: Meter>(
    job: &V,
    id: &V,
    generation: &V,
    status: Option<&str>,
) -> Result<bool, V::Error> {
    // Python numeric equality alone would grant generation 1 to true or 1.0.
    let issued = job.field("generation")?;
    Ok(issued.integer()
        && generation.integer()
        && issued.same(generation)?
        && job.field("job_id")?.same(id)?
        && job.field("state")?.string() == Some("running")
        && status.is_none_or(reviewable))
}

/// As in Codex model_request::check_budget, decide before sampling. Only
/// the host's current verification job may spend the reserved interval.
pub fn review_grant<V: Meter>(job: &V, runtime: &V) -> Result<Option<V>, V::Error> {
    if runtime.field("active_phase")?.string() != Some("verification") {
        return Ok(None);
    }
    let id = job.field("job_id")?;
    Ok((id
        .string()
        .is_some_and(|s| !s.is_empty() && s.chars().take(161).count() <= 160)
        && active(job, &id, &runtime.field("generation")?, None)?)
    .then_some(id))
}

pub fn settled_rows<T, E, S: AsRef<str>>(
    rows: impl IntoIterator<Item = Result<T, E>>,
    state: impl Fn(&T) -> Result<S, E>,
    verified: impl Fn(&T) -> Result<bool, E>,
    settled: impl Fn(&T) -> Result<bool, E>,
) -> Result<bool, E> {
    for item in rows {
        let row = item?;
        if !matches!(state(&row)?.as_ref(), "missing" | "skipped")
            && !verified(&row)?
            && !settled(&row)?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Compensation binds the original job, signed report and current evidence
/// before the host performs any review against live business data.
pub fn restored<V: View>(
    job: &V,
    id: &V,
    identity: &V,
    report: &V,
    intact: impl FnOnce(&V) -> Result<bool, V::Error>,
    review: impl FnOnce(&V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    let Some(live) = identity.get("job_id")? else {
        return Ok(false);
    };
    if !id.same(&live)? {
        return Ok(false);
    }
    Ok(report.is_object()
        && job
            .field("report_digest")?
            .same(&report.field("report_digest")?)?
        && intact(report)?
        && same_input(report, job)?
        && same_input(job, identity)?
        && review(report)?)
}
#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use crate::review_schedule::{review_recovery, ATTEMPT_LIMIT};
    use crate::verification::Row;
    use crate::{context::View, outcomes::Receipt, permission::execution_scope_matches};
    use pyo3::{
        exceptions::{PyKeyError, PyTypeError, PyValueError},
        intern,
        prelude::*,
        types::PyDict,
    };

    type Value<'py> = Bound<'py, PyAny>;
    type Policy<'py> = (Value<'py>, Value<'py>, Value<'py>);
    type Checks<'py> = (Value<'py>, Value<'py>, Value<'py>, Value<'py>);

    // Preserve the original unsourced key for legacy receipts. New undo steps
    // bind exactly one source, including when the registry changes on resume.
    #[pyfunction]
    fn compensation_identity(
        run_id: &str,
        tool_id: &str,
        action: &str,
        params: &Row<'_>,
        dependencies: &Value<'_>,
        source_step_id: &str,
        digest: &Value<'_>,
    ) -> PyResult<Option<(String, String)>> {
        let Some(mut sources) = dependencies.list() else {
            return Ok(None);
        };
        let key = PyDict::new(params.py());
        key.set_item("run_id", run_id)?;
        key.set_item("tool_id", tool_id)?;
        key.set_item("action", action)?;
        key.set_item("params", params)?;
        if let Some(source) = sources.next() {
            if sources.next().is_some()
                || !source.is_string()
                || (!source_step_id.is_empty() && !source.eq(source_step_id)?)
            {
                return Ok(None);
            }
            key.set_item("source_step_id", source)?;
        }
        let id: String = digest.call1((key,))?.extract()?;
        let node = format!("compensation_{id}");
        let step = format!("step_{node}");
        Ok(Some((node, step)))
    }

    // A missing receipt does not authorize replay. Only a proven unstarted
    // attempt can be reconsidered under the current actor and approval policy.
    #[pyfunction]
    fn compensation_admission(
        run: &Value<'_>,
        step: &Value<'_>,
        prior: &Value<'_>,
        legacy: bool,
        blocked: bool,
        checks: Policy<'_>,
    ) -> PyResult<&'static str> {
        if !prior.is_truthy()? {
            if legacy {
                return Ok("unknown");
            }
        } else if !prior.field("outcome")?.equals("not_started")? {
            let accepted = prior.yes("success")?;
            return Ok(if accepted { "unknown" } else { "hold" });
        }
        let (verified, recovery, pending) = checks;
        if blocked || !verified.call1((run, step))?.is_truthy()? {
            return Ok("blocked");
        }
        let mut settled_failure = false;
        for item in run.getattr("steps")?.try_iter()? {
            let output = item?.getattr("output")?;
            if output.is_truthy()? {
                let decision = recovery.call1((&output,))?;
                match decision.get_item("recovery_action")?.string() {
                    Some("reconcile" | "resume") => return Ok("blocked"),
                    Some("stop" | "repair" | "retry") => settled_failure |= output.no("success")?,
                    _ => (),
                }
            }
        }
        let meta = run.getattr("metadata")?;
        let state = dict_field!(meta.cast::<PyDict>()?, "recovery");
        let blocked = matches!(
            run.getattr("status")?.string(),
            Some("unknown" | "cancelled" | "rejected" | "timed_out")
        ) || pending.call1((run,))?.is_truthy()?
            || (state.is_truthy()?
                && state
                    .call_method1("get", ("state",))?
                    .eq("manual_reconciliation_required")?)
            || (meta.marked("non_retryable")? && !settled_failure);
        Ok(if blocked { "blocked" } else { "dispatch" })
    }

    #[pyfunction]
    fn goal_report_intact(report: &Row<'_>, digest: &Value<'_>) -> PyResult<bool> {
        let data = report.copy()?;
        let expected = data.call_method1("pop", ("report_digest", data.py().None()))?;
        expected.eq(digest.call1((data,))?)
    }

    #[pyfunction]
    fn goal_report_matches(
        job: &Row<'_>,
        report: &Row<'_>,
        version: &Value<'_>,
        digest: &Value<'_>,
    ) -> PyResult<Option<bool>> {
        super::report_matches(job.as_any(), report.as_any(), version, || {
            goal_report_intact(report, digest)
        })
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
        super::verified_receipt(
            job,
            metadata.as_any(),
            report.as_any(),
            output,
            version,
            || execution_scope_matches(job.cast()?, current.call0()?.cast()?),
        )
    }
    #[pyfunction]
    fn goal_review_active(
        job: &Row<'_>,
        job_id: &Value<'_>,
        generation: &Value<'_>,
        status: Option<&str>,
    ) -> PyResult<bool> {
        super::active(job.as_any(), job_id, generation, status)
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
            if !super::settled_rows(
                rows.try_iter()?,
                |row| {
                    state
                        .call1((row,))?
                        .extract::<pyo3::pybacked::PyBackedStr>()
                },
                |row| verified.call1((row,))?.is_truthy(),
                |row| settled.call1((row,))?.is_truthy(),
            )? {
                return Ok(false);
            }
        } else if !id.is_instance_of::<pyo3::types::PyString>() {
            return Ok(false);
        }
        // Only damages to the original snapshot are inconclusive here. Metering
        // and receipt checks above, and operational failures, must still propagate.
        let validate = || -> PyResult<bool> {
            let (identity, evidence): (Row<'_>, Value<'_>) = snapshot
                .call1((run, rows, job.as_any().get_item("output")?))?
                .extract()?;
            let Some((_, _, _, review)) = &checks else {
                return id.eq(identity.as_any().get_item("job_id")?);
            };
            let report = dict_field!(&meta, "runtime_goal_verification");
            super::restored(
                job.as_any(),
                &id,
                identity.as_any(),
                &report,
                |report| goal_report_intact(report.cast()?, &digest),
                |report| review.call1((run, &job, report, evidence))?.is_truthy(),
            )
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
        m.add_function(wrap_pyfunction!(compensation_identity, m)?)?;
        m.add_function(wrap_pyfunction!(compensation_admission, m)?)?;
        m.add("REVIEW_ATTEMPT_LIMIT", ATTEMPT_LIMIT)?;
        m.add_function(wrap_pyfunction!(goal_report_intact, m)?)?;
        m.add_function(wrap_pyfunction!(goal_report_matches, m)?)?;
        m.add_function(wrap_pyfunction!(verified_goal_receipt, m)?)?;
        m.add_function(wrap_pyfunction!(goal_review_active, m)?)?;
        m.add_function(wrap_pyfunction!(goal_recovery, m)?)
    }
}
#[test]
fn review_and_compensation_require_the_same_hierarchy() {
    use serde_json::json;
    let job = &json!({"job_id":"j","report_digest":"r"});
    let mut report =
        json!({"verifier_version":1,"report_digest":"r","status":"verified","accepted":true});
    assert_eq!(
        report_matches(&job, &&report, &&json!(1), || Ok(true)).unwrap(),
        Some(true)
    );
    report["hierarchy_digest"] = json!(null);
    assert_eq!(
        report_matches(&job, &&report, &&json!(1), || Ok(true)).unwrap(),
        Some(false)
    );
    assert!(!restored(
        &job,
        &&json!("j"),
        &job,
        &&report,
        |_| Ok(true),
        |_| panic!()
    )
    .unwrap());
}
