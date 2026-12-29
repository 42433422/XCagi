//! Tool and review budgets scoped to the original invocation.
#[cfg(feature = "python")]
use pyo3::{
    exceptions::{PyTypeError, PyValueError},
    prelude::*,
    types::{PyFloat, PyInt},
};

type Intervals = Vec<[f64; 2]>;

const INVALID: &str = "original active time budget is invalid";

pub const DEFAULT_TOOL_TIMEOUT_SECONDS: f64 = 60.;

/// Startup is separate from file-stage renewal. A malformed or empty batch
/// still gets its startup floor, but only a bound input permits renewal.
pub fn tool_budget<V: crate::context::View>(
    tool: &str,
    action: &str,
    params: &V,
    default: f64,
) -> Result<(f64, bool), V::Error> {
    let base = if default > 0. {
        default
    } else {
        DEFAULT_TOOL_TIMEOUT_SECONDS
    };
    if tool != "elt_import" || !matches!(action, "preview" | "execute") {
        return Ok((base, false));
    }
    let paths = params.field("file_paths")?;
    let extra = paths
        .list()
        .map_or(0, |files| files.len().saturating_sub(1));
    let renew = paths.truthy()?
        || if action == "preview" {
            params.field("file_path")?.truthy()?
        } else {
            params.field("run_ids")?.truthy()? || params.field("run_id")?.truthy()?
        };
    Ok((base.max(90. + 15. * extra as f64), renew))
}

#[cfg(feature = "python")]
#[pyfunction(name = "tool_budget")]
fn py_tool_budget(
    tool: &str,
    action: &str,
    params: &Bound<'_, PyAny>,
    default: f64,
) -> PyResult<(f64, bool)> {
    tool_budget(tool, action, params, default)
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn named_tool_timeout_seconds(name: &str) -> Option<f64> {
    let file = name.starts_with("elt_")
        || matches!(
            name,
            "parse_office_file" | "office_parse_elt" | "data_docking"
        );
    (!file).then_some(8.)
}

/// Like Codex ExecExpiration, a local timeout cannot displace an inherited
/// stop. Infinity means no local limit, never a reset of the parent budget.
#[cfg_attr(feature = "python", pyfunction)]
pub fn io_seconds(limit: f64, inherited: f64) -> f64 {
    if limit > 0. && inherited > 0. {
        limit.min(inherited)
    } else {
        0.
    }
}

pub const REVIEW_MAX_SECONDS: f64 = 90.0;

#[cfg_attr(feature = "python", pyfunction)]
pub fn verification_time_seconds(total_seconds: f64) -> f64 {
    (total_seconds / 4.).min(REVIEW_MAX_SECONDS)
}

/// Share the original work gate (Codex session/rollout_budget.rs). Keep
/// one executable call and at most one extra attempt for multi-batch review.
#[cfg_attr(feature = "python", pyfunction)]
pub fn review_envelope(
    limit: usize,
    remaining: usize,
    batches: usize,
    seconds: f64,
) -> Option<(usize, usize, f64)> {
    if remaining > limit || remaining <= batches.max(1) || !seconds.is_finite() || seconds <= 0. {
        return None;
    }
    let ceiling = remaining - 1;
    if batches > 1 {
        let window = (seconds * 0.75).min(REVIEW_MAX_SECONDS.max(batches as f64 * 15.));
        Some((batches, ceiling.min(batches + 1), window))
    } else {
        let cap = ceiling.min(3);
        let reserved = (limit / 4).clamp(1, cap);
        Some((reserved, cap, verification_time_seconds(seconds)))
    }
}

/// A settled replay can be inspected even when the same prompt would
/// no longer fit. It must never authorize another model request.
#[cfg_attr(feature = "python", pyfunction)]
pub fn review_output_tokens(
    capacity: usize,
    remaining: i64,
    attempt: usize,
    estimate: (bool, usize, usize, usize),
    replay: bool,
    segment: Option<usize>,
) -> Option<usize> {
    let available = remaining.saturating_sub(256);
    if capacity < 512 || (available < 512 && !replay) {
        return None;
    }
    let (reasoning, chars, rows, bytes) = estimate;
    let projected = if let Some(count) = segment {
        512usize.saturating_add(384usize.saturating_mul(count))
    } else {
        let floor: usize = if reasoning { 8192 } else { 2048 };
        let evidence = chars
            .saturating_add(rows.saturating_mul(384))
            .saturating_add(1024);
        floor
            .max(evidence)
            .max(bytes.div_ceil(8).min(32768))
            .saturating_mul(attempt)
    };
    Some(projected.min(capacity).min(available.max(512) as usize))
}

/// Keep stable ties including signed zero.
pub fn merge(intervals: &mut Intervals) -> Result<(), &'static str> {
    if intervals
        .iter()
        .flatten()
        .any(|t| !t.is_finite() || *t < 0.0)
    {
        return Err(INVALID);
    }
    if intervals.iter().any(|[start, end]| end < start) {
        return Err("active time interval ends before it starts");
    }
    intervals.retain(|[start, end]| end > start);
    intervals.sort_by(|a, b| a.partial_cmp(b).unwrap());
    intervals.dedup_by(|[start, end], prior| {
        if *start > prior[1] {
            return false;
        }
        prior[1] = prior[1].max(*end);
        true
    });
    Ok(())
}

/// Python 3.12+ sum uses Neumaier compensation. Persisted totals are compared exactly.
pub fn duration(intervals: &[[f64; 2]], compensated: bool) -> f64 {
    positive_sum(
        intervals.iter().map(|[start, end]| end - start),
        compensated,
    )
}

pub(crate) fn positive_sum(deltas: impl IntoIterator<Item = f64>, compensated: bool) -> f64 {
    let (mut sum, mut correction) = (0.0_f64, 0.0);
    for delta in deltas {
        let next = sum + delta;
        if compensated {
            correction += (sum.max(delta) - next) + sum.min(delta);
        }
        sum = next;
    }
    if correction.is_finite() {
        sum += correction;
    }
    sum
}

#[cfg(feature = "python")]
fn valid(value: Option<f64>) -> PyResult<f64> {
    value
        .filter(|&n| n.is_finite() && n >= 0.0)
        .ok_or_else(|| PyValueError::new_err(INVALID))
}

#[cfg(feature = "python")]
#[pyfunction]
fn time_seconds(value: &Bound<'_, PyAny>) -> PyResult<f64> {
    if value.is_exact_instance_of::<PyFloat>() || value.is_exact_instance_of::<PyInt>() {
        valid(value.extract().ok())
    } else {
        valid(None)
    }
}

#[cfg(feature = "python")]
#[pyfunction]
fn verification_window<'py>(
    job: &Bound<'py, PyAny>,
    runtime: &Bound<'py, PyAny>,
) -> PyResult<(Option<Bound<'py, PyAny>>, f64)> {
    use crate::context::View;
    let grant = crate::goal_receipts::review_grant(job, runtime)?;
    let deadline = if grant.is_some() {
        None
    } else {
        runtime.get("execution_deadline_at")?
    };
    let deadline = deadline.unwrap_or(runtime.field("deadline_at")?);
    Ok((grant, time_seconds(&deadline).unwrap_or(0.0)))
}

#[cfg(feature = "python")]
fn extend(intervals: &mut Intervals, rows: &Bound<'_, PyAny>) -> PyResult<()> {
    for item in rows.try_iter()? {
        let row = item?;
        let mut pair = match row.try_iter() {
            Err(err) if err.is_instance_of::<PyTypeError>(row.py()) => {
                return Err(PyTypeError::new_err(format!(
                    "cannot unpack non-iterable {} object",
                    row.get_type().name()?
                )));
            }
            result => result?,
        };
        let mut take = |n| {
            pair.next().transpose()?.ok_or_else(|| {
                PyValueError::new_err(format!("not enough values to unpack (expected 2, got {n})"))
            })
        };
        let (start, end) = (take(0)?, take(1)?);
        if pair.next().transpose()?.is_some() {
            return Err(PyValueError::new_err(
                "too many values to unpack (expected 2)",
            ));
        }
        intervals.push([time_seconds(&start)?, time_seconds(&end)?]);
    }
    Ok(())
}

#[cfg(feature = "python")]
#[pyfunction]
fn interval_union(intervals: &Bound<'_, PyAny>) -> PyResult<Intervals> {
    let mut merged = Vec::new();
    extend(&mut merged, intervals)?;
    merge(&mut merged).map_err(PyValueError::new_err)?;
    Ok(merged)
}

#[cfg(feature = "python")]
#[pyfunction]
fn active_time_totals(
    state: &Bound<'_, PyAny>,
    extra: &Bound<'_, PyAny>,
) -> PyResult<(Intervals, f64, f64)> {
    let mut measured = Vec::new();
    extend(&mut measured, &state.get_item("measured")?)?;
    extend(&mut measured, extra)?;
    merge(&mut measured).map_err(PyValueError::new_err)?;
    let (elapsed, reserved) = totals(state, &measured)?;
    Ok((measured, elapsed, reserved))
}

#[cfg(feature = "python")]
fn totals(state: &Bound<'_, PyAny>, measured: &[[f64; 2]]) -> PyResult<(f64, f64)> {
    let compensated = state.py().version_info().minor >= 12;
    let elapsed = duration(measured, compensated);
    let mut pending = Vec::new();
    let unconfirmed = state.get_item("unconfirmed")?.call_method0("values")?;
    for row in unconfirmed.try_iter()? {
        let row = row?;
        pending.push([
            time_seconds(&row.get_item("start")?)?,
            time_seconds(&row.get_item("end")?)?,
        ]);
    }
    let mut reserved = 0.0;
    if !pending.is_empty() {
        pending.extend_from_slice(measured);
        merge(&mut pending).map_err(PyValueError::new_err)?;
        reserved = (duration(&pending, compensated) - elapsed).max(0.0);
    }
    let total = valid(Some(
        time_seconds(&state.get_item("initial_seconds")?)? + elapsed,
    ))?;
    let legacy = time_seconds(&state.call_method1("get", ("legacy_reserved_seconds", 0))?)?;
    Ok((total, valid(Some(reserved + legacy))?))
}

/// Both unions are sorted and disjoint. Equal elapsed time cannot excuse a gap.
pub fn preserves_intervals(previous: &[[f64; 2]], mut measured: &[[f64; 2]]) -> bool {
    for [start, end] in previous {
        while matches!(measured.first(), Some([_, stop]) if stop <= start) {
            measured = &measured[1..];
        }
        if !matches!(measured.first(), Some([lo, hi]) if lo <= start && hi >= end) {
            return false;
        }
    }
    true
}

#[cfg(feature = "python")]
#[pyfunction]
fn validate_active_time(
    runtime: &Bound<'_, PyAny>,
    state: &Bound<'_, PyAny>,
    previous: Option<&Bound<'_, PyAny>>,
) -> PyResult<()> {
    use crate::context::View;
    let measured = interval_union(&state.get_item("measured")?)?;
    if let Some(old) = previous {
        let prior = interval_union(&old.get_item("measured")?)?;
        if !preserves_intervals(&prior, &measured) {
            return Err(PyValueError::new_err(
                "measured active time cannot decrease",
            ));
        }
    }
    let (elapsed, reserved) = totals(state, &measured)?;
    if !runtime.field("active_seconds")?.eq(elapsed)?
        || !runtime.field("active_reserved_seconds")?.eq(reserved)?
    {
        return Err(PyValueError::new_err(
            "active time totals differ from original interval evidence",
        ));
    }
    Ok(())
}

/// Measured activity excludes the unobserved tail. Never lend a review
/// reserve or unresolved legacy time to a new execution attempt.
pub fn remaining(
    limit: f64,
    elapsed: f64,
    pending: f64,
    execution: Option<(f64, f64, bool)>,
) -> f64 {
    let available = limit - elapsed - pending;
    let Some((frozen, promised, unresolved)) = execution else {
        return available;
    };
    let headroom = available - frozen.max(promised);
    if unresolved {
        headroom.min(0.0)
    } else {
        headroom
    }
}

#[cfg(feature = "python")]
#[pyfunction]
fn active_time_remaining(
    state: &Bound<'_, PyAny>,
    extra: &Bound<'_, PyAny>,
    limit: &Bound<'_, PyAny>,
    promised: &Bound<'_, PyAny>,
    verification: bool,
) -> PyResult<f64> {
    use crate::context::View;
    // Keep the merged intervals in Rust on read-only budget checks.
    let (_, elapsed, pending) = active_time_totals(state, extra)?;
    let limit = time_seconds(limit)?;
    let execution = if verification {
        None
    } else {
        Some((
            time_seconds(&state.get_item("verification_seconds")?)?,
            time_seconds(promised)?,
            state.field("legacy_unresolved")?.truthy()?,
        ))
    };
    Ok(remaining(limit, elapsed, pending, execution))
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("DEFAULT_TOOL_TIMEOUT_SECONDS", DEFAULT_TOOL_TIMEOUT_SECONDS)?;
    m.add_function(wrap_pyfunction!(py_tool_budget, m)?)?;
    m.add_function(wrap_pyfunction!(named_tool_timeout_seconds, m)?)?;
    m.add_function(wrap_pyfunction!(io_seconds, m)?)?;
    m.add("REVIEW_MAX_SECONDS", REVIEW_MAX_SECONDS)?;
    m.add_function(wrap_pyfunction!(verification_time_seconds, m)?)?;
    m.add_function(wrap_pyfunction!(review_envelope, m)?)?;
    m.add_function(wrap_pyfunction!(review_output_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(verification_window, m)?)?;
    m.add_function(wrap_pyfunction!(active_time_remaining, m)?)?;
    m.add_function(wrap_pyfunction!(time_seconds, m)?)?;
    m.add_function(wrap_pyfunction!(interval_union, m)?)?;
    m.add_function(wrap_pyfunction!(validate_active_time, m)?)?;
    m.add_function(wrap_pyfunction!(active_time_totals, m)?)
}

#[test]
fn overlapped_work_is_charged_once() {
    let mut work = vec![[4., 6.], [1., 4.], [2., 3.], [7., 7.]];
    merge(&mut work).unwrap();
    assert_eq!(work, [[1., 6.]]);
    assert_eq!(duration(&work, true), 5.);
    assert_eq!(merge(&mut vec![[f64::NAN, 2.]]), Err(INVALID));
    assert_eq!(remaining(20., 5., 3., None), 12.);
    assert_eq!(remaining(20., 5., 3., Some((10., 8., false))), 2.);
    assert_eq!(remaining(20., 5., 3., Some((8., 10., true))), 0.);
    assert_eq!(remaining(20., 5., 3., Some((8., 13., true))), -1.);
}
