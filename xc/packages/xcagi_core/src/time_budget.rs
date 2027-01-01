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

pub const REVIEW_MAX_SECONDS: f64 = 150.0;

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

/// Like Codex's memory job ownership token, worker reuse never renews the
/// previous generation. The SQL lookup already binds the run on a read.
#[cfg(feature = "python")]
#[pyfunction]
fn time_claim_matches(segment: &Bound<'_, PyAny>, row: &Bound<'_, PyAny>) -> PyResult<bool> {
    use pyo3::intern;
    let py = row.py();
    let owner = segment.get_item(intern!(py, "lease_owner"))?;
    let count = segment.get_item(intern!(py, "execution_count"))?;
    Ok(owner.eq(row.getattr(intern!(py, "lease_owner"))?)?
        && count.eq(row.getattr(intern!(py, "execution_count"))?)?)
}

/// Work only on the locked queue projection. Recheck parent authority on
/// each matching segment; no amount of elapsed time grants that authority.
#[cfg(feature = "python")]
#[pyfunction]
fn advance_queue_time<'p>(
    segments: &Bound<'p, PyAny>,
    row: &Bound<'p, PyAny>,
    child: &Bound<'p, PyAny>,
    owns: &Bound<'p, PyAny>,
    stamp: &Bound<'p, PyAny>,
    now: &Bound<'p, PyAny>,
    finished: bool,
) -> PyResult<(bool, bool)> {
    use crate::context::View;
    use pyo3::intern;
    let py = row.py();
    let observed = intern!(py, "observed_at");
    let expiry = intern!(py, "lease_expires_at");
    let mut changed = false;
    let mut mismatch = false;
    for item in segments.try_iter()? {
        let segment = item?;
        if !segment.field("finished_at")?.is_none()
            || !segment
                .get_item(intern!(py, "lease_run_id"))?
                .eq(row.getattr(intern!(py, "run_id"))?)?
            || !time_claim_matches(&segment, row)?
        {
            continue;
        }
        if !owns.call1((child,))?.is_truthy()? {
            mismatch = true;
            continue;
        }
        // These three scalar fields are the only mutable part of the segment.
        // Compare them directly, without cloning the full execution history.
        let prior = segment.get_item(observed)?;
        let heartbeat = stamp.call1((row.getattr(intern!(py, "heartbeat_at"))?,))?;
        let mut seen = if heartbeat.gt(&prior)? {
            heartbeat
        } else {
            prior.clone()
        };
        let expires = stamp.call1((row.getattr(expiry)?,))?;
        changed |= finished || segment.field("lease_expires_at")?.ne(&expires)?;
        segment.set_item(expiry, expires)?;
        if finished {
            let stop = stamp.call1((now,))?;
            if stop.gt(&seen)? {
                seen = stop;
            }
            segment.set_item(intern!(py, "finished_at"), &seen)?;
        }
        changed |= seen.ne(prior)?;
        segment.set_item(observed, seen)?;
    }
    Ok((changed, mismatch))
}

/// A child's run and task must match the very same parent call, even
/// when several model turns refer to one dispatched child.
#[cfg(feature = "python")]
#[pyfunction]
fn time_child_owned<'py>(
    parent: &Bound<'py, PyAny>,
    child: &Bound<'py, PyAny>,
    call: &Bound<'py, PyAny>,
    tenant: &Bound<'py, PyAny>,
    module: &Bound<'py, PyAny>,
) -> PyResult<bool> {
    use pyo3::intern;
    let py = child.py();
    use crate::goal_admission::CheckpointFields;
    let context = child
        .getattr(intern!(py, "metadata"))?
        .read("runtime_context")?;
    if child
        .getattr(intern!(py, "user_id"))?
        .ne(parent.getattr(intern!(py, "user_id"))?)?
        || tenant.call1((child,))?.ne(tenant.call1((parent,))?)?
        || module.call1((child,))?.ne(module.call1((parent,))?)?
    {
        return Ok(false);
    }
    let field = |key| {
        if context.is_truthy()? {
            context.read(key)
        } else {
            Ok(py.None().into_bound(py))
        }
    };
    if field("parent_run_id")?.ne(parent.getattr(intern!(py, "run_id"))?)? {
        return Ok(false);
    }
    let task = field("task_id")?;
    let task = if task.is_truthy()? {
        task.str()?
    } else {
        intern!(py, "").clone()
    };
    Ok(task.as_any().eq(call.read("child_task_id")?)?
        && call
            .read("child_run_id")?
            .eq(child.getattr(intern!(py, "run_id"))?)?)
}

#[cfg(feature = "python")]
type TimeEntry<'py> = (Bound<'py, PyAny>, Bound<'py, PyAny>);

/// Return a fold input, an unresolved legacy marker, or no charge for a
/// pristine waiting child. Missing evidence cannot replenish the budget.
#[cfg(feature = "python")]
#[pyfunction]
fn child_time_entry<'py>(
    child: &Bound<'py, PyAny>,
    parent_id: &Bound<'py, PyAny>,
    child_id: &Bound<'py, PyAny>,
    call_id: &Bound<'py, PyAny>,
    calls: &Bound<'py, PyAny>,
    state: &Bound<'py, PyAny>,
    error: &Bound<'py, PyAny>,
) -> PyResult<Option<TimeEntry<'py>>> {
    use crate::goal_admission::CheckpointFields;
    use pyo3::types::{PyDict, PyTuple};
    let py = child.py();
    let meta = child.getattr("metadata")?;
    let get = |obj: &Bound<'py, PyAny>, key: &'static str| {
        if obj.is_truthy()? {
            obj.read(key)
        } else {
            Ok(py.None().into_bound(py))
        }
    };
    let execution = meta.read("execution")?;
    let active = get(&execution, "active_time")?;
    if active.is_truthy()? {
        let key = get(&active, "parent_call_id")?;
        if get(&active, "version")?.ne(1)?
            || get(&active, "parent_run_id")?.ne(parent_id)?
            || !calls.contains(&key)?
            || calls
                .get_item(active.get_item("parent_call_id")?)?
                .read("child_run_id")?
                .ne(child_id)?
        {
            return Err(PyErr::from_value(
                error.call1(("evidence_mismatch", "原子任务活动记录身份无效"))?,
            ));
        }
        return Ok(Some((child_id.clone(), active.get_item("segments")?)));
    }
    let started = || -> PyResult<bool> {
        if child.getattr("tool_calls")?.is_truthy()?
            || get(&execution, "started_at")?.is_truthy()?
            || get(&meta.read("dispatch")?, "started_at")?.is_truthy()?
        {
            return Ok(true);
        }
        for step in child.getattr("steps")?.try_iter()? {
            let step = step?;
            if step.getattr("started_at")?.is_truthy()?
                || step.getattr("attempt_count")?.is_truthy()?
            {
                return Ok(true);
            }
        }
        let status = child.getattr("status")?;
        status.hash()?;
        Ok(!matches!(
            status.extract::<&str>().unwrap_or(""),
            "queued" | "waiting_user" | "waiting_approval" | "waiting_input" | "waiting_auth"
        ))
    };
    if !started()? {
        return Ok(None);
    }
    let marker = PyDict::new(py);
    marker.set_item("reason", "missing_execution_intervals")?;
    marker.set_item("parent_call_id", call_id)?;
    state
        .call_method1("setdefault", ("legacy_unresolved", PyDict::new(py)))?
        .call_method1("setdefault", (child_id, marker))?;
    Ok(Some((
        py.None().into_bound(py),
        PyTuple::empty(py).into_any(),
    )))
}

/// Only host observations can advance an open child. Post evidence before
/// replacing its reserve, including the deadline tail of a lost lease.
#[cfg(feature = "python")]
#[pyfunction]
fn fold_time_segments<'p>(
    runtime: &Bound<'p, PyAny>,
    state: &Bound<'p, PyAny>,
    now: f64,
    children: &Bound<'p, PyAny>,
    observe: &Bound<'p, PyAny>,
    commit: &Bound<'p, PyAny>,
) -> PyResult<()> {
    use crate::context::View;
    use pyo3::types::PyDict;
    let pending = state.get_item("unconfirmed")?;
    let mut spans = Intervals::new();
    let mut legacy = false;
    let flush = |batch: &mut Intervals| commit.call1((runtime, std::mem::take(batch)));
    for pair in children.try_iter()? {
        let (child, segments): (Bound<'p, PyAny>, Bound<'p, PyAny>) = pair?.extract()?;
        if child.is_none() {
            legacy = true;
            continue;
        }
        for item in segments.try_iter()? {
            let row = item?;
            let key = format!("{}:{}", child.str()?, row.get_item("attempt")?.str()?);
            let stamp = |field: &str| time_seconds(&row.get_item(field)?);
            let start = stamp("started_at")?;
            let mut seen = start.max(stamp("observed_at")?);
            if !row.field("finished_at")?.is_none() {
                spans.push([start, start.max(stamp("finished_at")?)]);
                if pending.contains(&key)?
                    || (pending.is_truthy()?
                        && state.field("legacy_reserved_seconds")?.is_truthy()?)
                {
                    flush(&mut spans)?;
                    pending.call_method1("pop", (&key, row.null()))?;
                }
                continue;
            }
            let mut expiry = stamp("lease_expires_at")?;
            let active = if row.field("lease_run_id")?.is_truthy()? {
                let queue = observe.call1((&row,))?;
                if !queue.is_none() {
                    seen = seen.max(time_seconds(&queue.get_item("observed")?)?);
                    expiry = expiry.max(time_seconds(&queue.get_item("expires")?)?);
                }
                queue.field("active")?.is_true()
            } else {
                runtime.field("coordinator_active")?.is_true()
                    && runtime
                        .field("generation")?
                        .eq(row.get_item("parent_generation")?)?
            };
            seen = seen.min(expiry);
            spans.push([start, start.max(seen)]);
            flush(&mut spans)?;
            let (stop, status) = if active && expiry > now {
                (now, "live_unobserved")
            } else {
                (expiry.max(stamp("deadline_at")?), "lease_tail_unknown")
            };
            let tail = PyDict::new(row.py());
            tail.set_item("start", seen)?;
            tail.set_item("end", seen.max(stop))?;
            tail.set_item("state", status)?;
            pending.set_item(key, tail)?;
        }
    }
    flush(&mut spans)?;
    if legacy && !state.field("legacy_reserved_seconds")?.is_truthy()? {
        let remaining = time_seconds(&state.get_item("limit")?)?
            - time_seconds(&state.get_item("verification_seconds")?)?
            - time_seconds(&runtime.get_item("active_seconds")?)?
            - time_seconds(&runtime.get_item("active_reserved_seconds")?)?;
        state.set_item("legacy_reserved_seconds", remaining.max(0.0))?;
        commit.call1((runtime,))?;
    }
    Ok(())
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

/// Codex shares one work budget across threads. An XCAGI write must retain
/// the original observations, child attempts and independent review reserve.
#[cfg(feature = "python")]
#[pyfunction]
fn preserve_time_budget<'p>(
    metadata: &Bound<'p, PyAny>,
    previous: &Bound<'p, PyAny>,
    host_write: bool,
) -> PyResult<()> {
    use crate::context::View;
    use pyo3::types::PyDict;
    type Obj<'a> = Bound<'a, PyAny>;
    macro_rules! ensure {
        ($ok:expr => $why:expr) => {
            if !($ok) {
                return Err(PyValueError::new_err($why));
            }
        };
    }
    fn ledger<'a>(meta: &Obj<'a>) -> PyResult<Obj<'a>> {
        let value = match meta.get("xiaox_runtime")? {
            Some(v) => v,
            None => meta
                .get("codex_runtime")?
                .filter(View::is_object)
                .unwrap_or_else(|| meta.null()),
        };
        ensure!(!value.is_truthy()? || value.is_object() => INVALID);
        Ok(value)
    }
    fn matches(a: &Obj<'_>, b: &Obj<'_>, keys: &[&'static str]) -> PyResult<bool> {
        for &k in keys {
            if a.field(k)?.ne(b.field(k)?)? {
                return Ok(false);
            }
        }
        Ok(true)
    }
    fn seconds(v: &Obj<'_>, key: &'static str) -> PyResult<f64> {
        v.get(key)?.as_ref().map_or(Ok(0.), time_seconds)
    }
    let (prior, current) = (ledger(previous)?, ledger(metadata)?);
    let child = previous.field("execution")?.field("active_time")?;
    let next = metadata.field("execution")?.field("active_time")?;
    ensure!(host_write || (next.eq(&child)? && matches(&current, &prior, &[
        "active_budget", "active_reserved_seconds", "active_started_at", "deadline_at", "execution_deadline_at",
    ])?) => "active time accounting requires the original host transaction");
    let used = prior.get("active_seconds")?;
    if let Some(before) = &used {
        let after = current.get("active_seconds")?;
        ensure!(after.is_some() && seconds(&current, "active_seconds")? >= time_seconds(before)?
            => "original measured active time cannot decrease");
    }
    let config = current.field("runtime_config")?;
    let review = current.field("verification_budget")?;
    let original = prior.field("runtime_config")?;
    let limit = original.field("max_active_seconds")?;
    let reserve = prior.field("verification_budget")?.field("seconds")?;
    if !limit.is_none() {
        let value = config.field("max_active_seconds")?;
        ensure!(!value.is_none() && time_seconds(&value)? <= time_seconds(&limit)?
            => "original active time limit cannot increase or disappear");
    }
    if !reserve.is_none() {
        let value = review.field("seconds")?;
        ensure!(!value.is_none() && time_seconds(&value)? >= time_seconds(&reserve)?
            => "original verification time reserve cannot decrease or disappear");
    }
    let old = prior.field("active_budget")?;
    let new = current.field("active_budget")?;
    let frozen = old.is_truthy()?;
    if !frozen && new.is_truthy()? {
        let initial = new.get_item("initial_seconds")?;
        ensure!(if let Some(n) = used {initial.eq(n)?} else {initial.eq(0)?}
            => "time accounting must retain original pre-upgrade consumption");
    }
    if frozen || original.get("max_active_seconds")?.is_some() {
        let calls = prior.field("calls")?;
        if calls.is_truthy()? {
            const BINDING: &str = "original time budget child binding cannot change or disappear";
            let live = current.field("calls")?;
            ensure!(live.is_object() => BINDING);
            for (key, before) in calls.cast::<PyDict>()?.iter() {
                let after = live
                    .cast::<PyDict>()?
                    .get_item(key)?
                    .ok_or_else(|| PyValueError::new_err(BINDING))?;
                ensure!(before.is_object() && after.is_object()
                    && matches(&after, &before, &["child_task_id"])?
                    && (!before.field("child_run_id")?.is_truthy()? || matches(&after, &before, &["child_run_id"])?)
                    => BINDING);
            }
        }
    }
    if frozen {
        ensure!(new.is_truthy()? && matches(&new, &old, &["version", "initial_seconds", "limit", "verification_seconds"])?
            => "original active time budget cannot be reset");
        const LEGACY: &str = "legacy time uncertainty cannot be erased or refunded";
        if let Some(rows) = old.get("legacy_unresolved")? {
            let held = new.field("legacy_unresolved")?;
            for (key, expected) in rows.cast::<PyDict>()?.iter() {
                ensure!(held.is_object() && held.call_method1("get", (key,))?.eq(expected)? => LEGACY);
            }
        }
        ensure!(seconds(&new, "legacy_reserved_seconds")?.ge(&seconds(&old, "legacy_reserved_seconds")?) => LEGACY);
        ensure!(new.field("version")?.eq(1)? => "original active time accounting is invalid");
        validate_active_time(&current, &new, Some(&old))?;
        ensure!(old.get_item("limit")?.ge(seconds(&config, "max_active_seconds")?)?
            => "original active time limit cannot increase");
        let minimum = old.get_item("verification_seconds")?;
        let actual = review.get("seconds")?.unwrap_or_else(|| minimum.clone());
        ensure!(minimum.le(time_seconds(&actual)?)? => "independent verification time reserve cannot decrease");
    }
    if child.is_truthy()? {
        ensure!(next.is_truthy()? && matches(&next, &child, &["version", "parent_run_id", "parent_call_id"])?
            => "child time budget identity cannot change");
        let (prior, current) = (child.get_item("segments")?, next.get_item("segments")?);
        ensure!(current.len()? >= prior.len()? => "original child activity cannot be deleted");
        for pair in prior.try_iter()?.zip(current.try_iter()?) {
            let (before, after) = (pair.0?, pair.1?);
            ensure!(matches(&after, &before, &[
                "attempt", "started_at", "parent_generation", "lease_run_id", "lease_owner", "execution_count", "deadline_at",
            ])? && !after.get_item("observed_at")?.lt(before.get_item("observed_at")?)?
                => "original child activity cannot be rewritten");
            ensure!(before.field("finished_at")?.is_none() || after.eq(&before)? => "finished child activity is immutable");
        }
    }
    let context = previous.field("runtime_context")?;
    let delegated = child.is_truthy()? || context.field("source")?.eq("xiaox_runtime")?;
    if frozen || delegated {
        let current = metadata.field("runtime_context")?;
        ensure!(matches(&current, &context, &["parent_run_id", "parent_task_id", "root_run_id"])?
            && (!delegated || matches(&current, &context, &["source"])?)
            => "original time budget source or ancestry cannot change");
    }
    Ok(())
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("DEFAULT_TOOL_TIMEOUT_SECONDS", DEFAULT_TOOL_TIMEOUT_SECONDS)?;
    native_functions!(m; py_tool_budget, named_tool_timeout_seconds, io_seconds)?;
    m.add("REVIEW_MAX_SECONDS", REVIEW_MAX_SECONDS)?;
    native_functions!(m;
        verification_time_seconds, review_envelope, review_output_tokens, verification_window,
        active_time_remaining, time_seconds, interval_union, validate_active_time,
        preserve_time_budget, fold_time_segments, active_time_totals,
        time_claim_matches, advance_queue_time, time_child_owned, child_time_entry,
    )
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
