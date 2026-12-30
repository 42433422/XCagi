//! Employee calendar slots share ZoneInfo with the host. Resolve an ambiguous
//! civil time once (first fold), then compare real instants in UTC.
use crate::memory_graph::object;
use pyo3::{
    exceptions::{PyKeyError, PyTypeError, PyValueError},
    intern,
    prelude::*,
    types::{PyDict, PyTuple},
};

type Obj<'p> = Bound<'p, PyAny>;

fn instant<'p>(
    day: &Obj<'p>,
    hour: &Obj<'p>,
    minute: &Obj<'p>,
    utc: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = day.py();
    let time = object!(py; hour:hour, minute:minute, second:0, microsecond:0, fold:0);
    day.call_method(intern!(py, "replace"), (), Some(&time))?
        .call_method1(intern!(py, "astimezone"), (utc,))
}

#[pyfunction]
fn employee_cron_slot<'p>(
    now: &Obj<'p>,
    hour: &Obj<'p>,
    minute: &Obj<'p>,
    offsets: &Bound<'p, PyTuple>,
    monthly: bool,
    direction: i8,
    utc: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = now.py();
    let convert = intern!(py, "astimezone");
    let current = now.call_method1(convert, (utc,))?;
    for offset in offsets.iter() {
        let day = if offset.is_truthy()? {
            now.add(offset)?
        } else {
            now.clone()
        };
        let candidate = instant(&day, hour, minute, utc)?;
        if direction != 0 && candidate.gt(&current)? != (direction > 0) {
            continue;
        }
        let slot = candidate.call_method1(convert, (now.getattr(intern!(py, "tzinfo"))?,))?;
        // Gaps move forward, but a whole missing date must not consume a monthly occurrence.
        let date = intern!(py, "date");
        if !monthly || slot.call_method0(date)?.eq(day.call_method0(date)?)? {
            return Ok(slot);
        }
    }
    Err(PyValueError::new_err(
        "employee cron has no enabled calendar slot",
    ))
}

#[pyfunction]
fn employee_cron_accepts<'p>(
    job: &Obj<'p>,
    slot: &Obj<'p>,
    zone: &Obj<'p>,
    utc: &Obj<'p>,
) -> PyResult<bool> {
    let py = job.py();
    let name = job.getattr(intern!(py, "timezone"))?;
    let tz = if name.is_truthy()? {
        zone.call1((name,))?
    } else {
        zone.call1(("UTC",))?
    };
    let convert = intern!(py, "astimezone");
    let local = slot.call_method1(convert, (tz,))?;
    let days = job.getattr(intern!(py, "monthdays"))?;
    if !days.is_truthy()? {
        return job
            .getattr(intern!(py, "weekdays"))?
            .contains(local.call_method0(intern!(py, "isoweekday"))?);
    }
    Ok(days.contains(local.getattr(intern!(py, "day"))?)?
        && instant(
            &local,
            &job.getattr(intern!(py, "hour"))?,
            &job.getattr(intern!(py, "minute"))?,
            utc,
        )?
        .eq(slot.call_method1(convert, (utc,))?)?)
}

#[pyfunction]
fn employee_cron_manual<'p>(
    job: &Obj<'p>,
    latest: &Obj<'p>,
    zone: &Obj<'p>,
    utc: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let due = job.getattr(intern!(job.py(), "next_run_at"))?;
    let convert = intern!(job.py(), "astimezone");
    if !due.is_none()
        && employee_cron_accepts(job, &due, zone, utc)?
        && due
            .call_method1(convert, (utc,))?
            .lt(latest.call_method1(convert, (utc,))?)?
    {
        return Ok(due);
    }
    Ok(latest.clone())
}

// As in Codex try_claim_stage1_job, only a receipt at or beyond the input
// watermark can suppress a new claim. Cross-account ticks also require task_id.
#[pyfunction]
fn employee_cron_covers<'p>(
    receipt: &Obj<'p>,
    slot: &Obj<'p>,
    parse: &Obj<'p>,
    require_task: bool,
) -> PyResult<bool> {
    let py = receipt.py();
    let get = intern!(py, "get");
    if !receipt.is_truthy()?
        || (require_task
            && !receipt
                .call_method1(get, (intern!(py, "task_id"),))?
                .is_truthy()?)
        || !receipt
            .call_method1(get, (intern!(py, "run_id"),))?
            .is_truthy()?
        || slot.is_none()
    {
        return Ok(false);
    }
    let covers = || -> PyResult<bool> {
        let saved = parse.call1((receipt.get_item(intern!(py, "scheduled_for"))?,))?;
        Ok(!saved.getattr(intern!(py, "tzinfo"))?.is_none() && saved.ge(slot)?)
    };
    match covers() {
        Err(e)
            if e.is_instance_of::<PyKeyError>(py)
                || e.is_instance_of::<PyValueError>(py)
                || e.is_instance_of::<PyTypeError>(py) =>
        {
            Ok(false)
        }
        result => result,
    }
}

native_functions!(pub(super) register; employee_cron_slot, employee_cron_accepts, employee_cron_manual, employee_cron_covers);
