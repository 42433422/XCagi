//! Codex ext/goal/src/runtime.rs rechecks active ownership on resume.
//! XCAGI also binds the admitted worker to its original queue generation.
use crate::{outcomes::Receipt, plan::Record};

/// A queued outer request and its admitted worker have different keys.
/// A disconnected synchronous worker cannot acquire a queued task.
pub fn worker<R: Receipt + Record>(
    requests: impl IntoIterator<Item = (R, R)>,
    pending: &R,
    claimed: bool,
    key: impl Fn(R) -> Result<R, R::Error>,
    next_generation: impl FnOnce() -> Result<bool, R::Error>,
    queued: impl FnOnce(R) -> Result<bool, R::Error>,
) -> Result<Option<R>, R::Error> {
    let mut worker = None;
    for (id, row) in requests {
        if !row.dictionary()? {
            return Ok(None);
        }
        if row.field("state")?.equals("admitted")? {
            let turn = row.field("turn_id")?;
            if turn.is_string() && id.same(&key(turn)?)? {
                if worker.is_some() {
                    return Ok(None);
                }
                worker = Some(id);
            }
        }
    }
    let Some(id) = worker else { return Ok(None) };
    if claimed != pending.field("state")?.equals("queued")?
        || (claimed
            && (!next_generation()?
                || !id.same(&key(pending.field("worker_turn_id")?)?)?
                || !queued(pending.field("request_key")?)?))
    {
        return Ok(None);
    }
    Ok(Some(id))
}

/// Bind the original receipt before consulting live delivery evidence.
pub fn review<R: Receipt>(
    job: &R,
    report: &R,
    version: &R,
    intact: impl FnOnce() -> Result<bool, R::Error>,
    complete: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    Ok(report.field("verifier_version")?.same(version)?
        && report
            .field("report_digest")?
            .same(&job.field("report_digest")?)?
        && intact()?
        && crate::review_schedule::same_input(report, job)?
        && (!job.field("state")?.equals("verified")? || complete()?))
}

/// Only charge the observed interval. Never count time spent offline.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn goal_recovery_stop(active: f64, started: f64, last: f64, deadline: f64) -> Option<f64> {
    let stop = if deadline < last { deadline } else { last };
    (active >= 0. && [active, started, stop].into_iter().all(f64::is_finite))
        .then_some(started.max(stop))
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn goal_recovery_decision(
    inventory: bool,
    state: &str,
    limit: f64,
    active: f64,
) -> (bool, bool, &'static str) {
    let exhausted = state != "verified" && (!limit.is_finite() || limit <= 0. || active >= limit);
    let resume = !exhausted
        && matches!(
            (inventory, state),
            (true, "running" | "frozen") | (false, "pending" | "needs_work")
        );
    let message = match (inventory, resume) {
        (true, true) => "原独立核验资料已保留，将在原任务继续。",
        (true, false) => "原核验资料已保留，原任务预算已耗尽。",
        (false, true) => "原业务回执已保留，独立核验将在原任务继续。",
        (false, false) => "原业务回执已保留，独立核验的原任务预算已耗尽。",
    };
    (exhausted, resume, message)
}

#[cfg(feature = "python")]
pub(super) mod host {
    use crate::verification::Row;
    use pyo3::{intern, prelude::*, types::PyDict};
    type Value<'py> = Bound<'py, PyAny>;

    #[pyfunction]
    fn goal_recovery_worker<'py>(
        requests: &Row<'py>,
        pending: &Row<'py>,
        current: &Row<'py>,
        claimed: bool,
        key: &Value<'py>,
    ) -> PyResult<Option<Value<'py>>> {
        let py = requests.py();
        super::worker(
            requests.iter(),
            pending.as_any(),
            claimed,
            |turn| key.call1((turn,)),
            || match pending.get_item(intern!(py, "generation"))? {
                Some(generation) => generation.add(1)?.eq(dict_field!(current, "generation")),
                None => dict_field!(current, "generation").eq(0),
            },
            |id| {
                let Some(row) = requests.get_item(id)? else {
                    return Ok(false);
                };
                Ok(row.is_truthy()? && dict_field!(row.cast::<PyDict>()?, "state").eq("queued")?)
            },
        )
    }
    #[pyfunction]
    fn goal_recovery_review<'py>(
        job: &Row<'py>,
        report: &Row<'py>,
        version: &Value<'py>,
        intact: &Value<'py>,
        complete: &Value<'py>,
    ) -> PyResult<bool> {
        super::review(
            job.as_any(),
            report.as_any(),
            version,
            || intact.call1((report,))?.is_truthy(),
            || complete.call0()?.is_truthy(),
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        use super::{goal_recovery_decision, goal_recovery_stop};
        m.add_function(wrap_pyfunction!(goal_recovery_review, m)?)?;
        m.add_function(wrap_pyfunction!(goal_recovery_stop, m)?)?;
        m.add_function(wrap_pyfunction!(goal_recovery_decision, m)?)?;
        m.add_function(wrap_pyfunction!(goal_recovery_worker, m)?)
    }
}

#[test]
fn offline_time_is_not_billed_or_replenished() {
    assert_eq!(goal_recovery_stop(9., 1., 8., 6.), Some(6.));
    assert_eq!(goal_recovery_stop(-1., 1., 8., 6.), None);
    assert!(!goal_recovery_decision(false, "needs_work", 10., 10.).1);
    assert!(goal_recovery_decision(true, "frozen", 10., 9.).1);
    assert!(!goal_recovery_decision(false, "verified", 10., 10.).0);
}
