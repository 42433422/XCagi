//! Like Codex stage-one jobs, only expired leases may be reclaimed. XCAGI
//! also binds the current worker generation and tenant before any write.
pub mod coordinator;
pub mod workers;
use crate::task::task_state;
#[cfg(feature = "python")]
use crate::verification::Row;
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyInt, PyList},
};
use std::sync::LazyLock;

#[cfg(feature = "python")]
type Value<'py> = Bound<'py, PyAny>;

// Codex exec-server publishes Exited separately from Closed. XCAGI requires
// explicit supervisor proof on Closed, independently of the parent's reap.
#[cfg(feature = "python")]
type WorkerReceipt<'py> = (Value<'py>, bool, Option<Value<'py>>, Option<bool>);

#[cfg(feature = "python")]
#[pyfunction]
fn worker_receipt<'py>(
    frame: &Value<'py>,
    pid: Value<'py>,
    exited: bool,
) -> PyResult<WorkerReceipt<'py>> {
    use crate::{context::View, outcomes::Receipt};
    let integer = |key| {
        let value = frame.field(key)?;
        Ok::<_, PyErr>(value.is_exact_instance_of::<PyInt>().then_some(value))
    };
    let invalid = || pyo3::exceptions::PyValueError::new_err("invalid worker lifecycle receipt");
    match frame.field("kind")?.string() {
        Some("ready") => Ok((integer("pid")?.ok_or_else(invalid)?, exited, None, None)),
        Some("exited") => Ok((pid, true, None, None)),
        Some("closed") => Ok((
            pid,
            frame.yes("exited")?,
            integer("exitcode")?,
            Some(frame.yes("clean")?),
        )),
        _ => Err(invalid()),
    }
}

#[cfg(feature = "python")]
#[pyfunction]
fn valid_claim(owner: &Value<'_>, count: &Value<'_>) -> PyResult<bool> {
    Ok(owner.is_truthy()? && count.is_exact_instance_of::<PyInt>() && count.gt(0)?)
}

fn leased(state: &str) -> bool {
    task_state("execution", state) == Some("running")
}

#[derive(Debug, PartialEq, Eq)]
pub enum Candidate<T> {
    Approval,
    Ready(T),
    Skip,
}

/// Targeting narrows work, never approval expiry. Read availability only
/// for in-scope rows and the lease only for recoveries.
pub fn candidate<T, E>(
    state: &str,
    targeted: bool,
    ready: impl FnOnce() -> Result<Option<T>, E>,
    expired: impl FnOnce() -> Result<bool, E>,
) -> Result<Candidate<T>, E> {
    let recover = match state {
        "waiting_approval" => return Ok(Candidate::Approval),
        _ if !targeted => return Ok(Candidate::Skip),
        "queued" => false,
        value if leased(value) => true,
        _ => return Ok(Candidate::Skip),
    };
    match ready()? {
        Some(value) if !recover || expired()? => Ok(Candidate::Ready(value)),
        _ => Ok(Candidate::Skip),
    }
}

/// A new generation displaces the old one even if the worker ID is reused.
pub fn live_claim<E>(
    state: &str,
    same_owner: impl FnOnce() -> Result<bool, E>,
    same_generation: impl FnOnce() -> Result<bool, E>,
    unexpired: impl FnOnce() -> Result<bool, E>,
) -> Result<bool, E> {
    Ok(leased(state) && same_owner()? && same_generation()? && unexpired()?)
}

#[cfg(feature = "python")]
#[pyfunction]
fn owns_lease(
    row: &Value<'_>,
    owner: &Value<'_>,
    count: &Value<'_>,
    now: &Value<'_>,
) -> PyResult<bool> {
    if !valid_claim(owner, count)? {
        return Ok(false);
    }
    let py = row.py();
    let state = row.getattr(intern!(py, "state"))?;
    live_claim(
        state.extract().unwrap_or(""),
        || row.getattr(intern!(py, "lease_owner"))?.eq(owner),
        || row.getattr(intern!(py, "execution_count"))?.eq(count),
        || {
            let expiry = row.getattr(intern!(py, "lease_expires_at"))?;
            Ok(expiry.is_truthy()? && expiry.gt(now)?)
        },
    )
}

// Approvals are observed globally, even for a targeted claim. They can
// only expire to rejection, so they can never join this poll's candidates.
#[cfg(feature = "python")]
#[pyfunction]
fn dispatch_candidates<'py>(
    rows: &Row<'py>,
    now: &Value<'py>,
    wanted: &Value<'py>,
    tenant: &Value<'py>,
) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyList>)> {
    let py = rows.py();
    let approvals = PyList::empty(py);
    let selected = PyList::empty(py);
    // Match by object identity after one keyed lookup. An absent or stale key
    // still requires the global approval scan, but must not admit another run.
    let target = if wanted.is_truthy()? {
        Some(match rows.get_item(wanted)? {
            Some(row) if row.getattr("run_id")?.eq(wanted)? => row,
            _ => py.None().into_bound(py),
        })
    } else {
        None
    };
    let state_key = intern!(py, "state");
    for (id, row) in rows.iter() {
        let state = row.getattr(state_key)?;
        let ready = || -> PyResult<_> {
            if !tenant.is_none() && !row.getattr(intern!(py, "tenant_id"))?.eq(tenant)? {
                return Ok(None);
            }
            let available = row.getattr(intern!(py, "available_at"))?;
            Ok(available.le(now)?.then_some(available))
        };
        let expired = || {
            let expiry = row.getattr(intern!(py, "lease_expires_at"))?;
            Ok(expiry.is_truthy()? && expiry.le(now)?)
        };
        let targeted = target.as_ref().is_none_or(|v| v.is(&row));
        let available = match candidate(state.extract().unwrap_or(""), targeted, ready, expired)? {
            Candidate::Approval => {
                approvals.append(row)?;
                continue;
            }
            Candidate::Skip => continue,
            Candidate::Ready(at) => at,
        };
        // The unique run key breaks ties after priority and timestamps.
        selected.append((
            row.getattr(intern!(py, "priority"))?,
            available,
            row.getattr(intern!(py, "created_at"))?,
            id,
            row,
        ))?;
    }
    selected.sort()?;
    for (i, entry) in selected.iter().enumerate() {
        selected.set_item(i, entry.get_item(4)?)?;
    }
    Ok((approvals, selected))
}

type Report<'a> = (&'a str, &'a str);

/// Like Codex completion watchers, prefer the final report after a failure.
/// XCAGI also fences unverified runs and keeps the original failure code.
#[cfg_attr(feature = "python", pyfunction)]
pub fn worker_outcome(receipt: Option<Report<'_>>, failed: bool, unverified: bool) -> Report<'_> {
    match (failed, receipt) {
        _ if unverified => crate::queue::VERIFY,
        (false, None) => ("failed", "worker_run_unavailable"),
        (true, None | Some(("failed", ""))) => ("failed", "worker_execution_failed"),
        (_, Some(result)) => result,
    }
}

/// A renewal must come no later than halfway through the shortest lease.
#[cfg_attr(feature = "python", pyfunction)]
pub fn dispatch_intervals(
    poll: f64,
    lease: f64,
    heartbeat: f64,
    recovery: f64,
) -> (f64, f64, f64, f64) {
    let lease = lease.max(3.0);
    (
        poll.max(0.02),
        lease,
        heartbeat.max(0.5).min(lease / 2.0),
        if recovery.is_nan() {
            120.0
        } else {
            recovery.clamp(0.01, 120.0)
        },
    )
}

/// Cap idle sleeps by the earliest live heartbeat. An outage still needs a
/// short backoff even when an overdue renewal would otherwise busy-loop.
#[cfg_attr(feature = "python", pyfunction)]
pub fn renewal_delay(poll: f64, failed: bool, remaining: Option<f64>) -> f64 {
    let budget = if failed { poll.max(1.0) } else { poll };
    let delay = remaining.map_or(budget, |due| budget.min(due.max(0.0)));
    if failed {
        delay.max(0.02)
    } else {
        delay
    }
}

// As in Codex reclamation, only registered observers can own a scan. Preserve
// order and cursor/readback contracts across SQL availability and restart.
type Name = &'static str;
type Scan = (Name, Option<Name>, Name, Name);
#[cfg_attr(feature = "python", pyfunction)]
pub fn recovery_plan(durable: bool, pending: bool) -> (Vec<Scan>, Vec<Scan>) {
    type Observer = (Name, Name, Option<Name>, Name, Name);
    static ROWS: LazyLock<Vec<Observer>> = LazyLock::new(|| {
        serde_json::from_str(include_str!("dispatcher/observers.json")).expect("observer catalog")
    });
    let (mut scans, mut consumers) = (Vec::new(), Vec::new());
    for &(scope, kind, module, callback, mode) in ROWS.iter() {
        let row = (kind, module, callback, mode);
        match scope {
            "sql" if !durable => continue,
            "pending" if !pending => continue,
            "always" | "sql" | "pending" => scans.push(row),
            "consumer" => consumers.push(row),
            _ => panic!("unknown observer scope {scope}"),
        }
    }
    (scans, consumers)
}

#[cfg(feature = "python")]
static PLAN: LazyLock<(Vec<Scan>, Vec<Scan>)> = LazyLock::new(|| recovery_plan(true, true));

// Codex ModelsRefreshWorker keeps its original cancellation token. Recheck
// after a blocking import, before handing the host any SQL or cursor work.
#[cfg(feature = "python")]
fn invoke_observer<'py>(
    (_, module, function, mode): Scan,
    load: &Value<'py>,
    stopped: &Value<'py>,
    repository: &Value<'py>,
    extra: Option<(&Value<'py>, &Value<'py>)>,
) -> PyResult<Option<Value<'py>>> {
    let callback = load.call1((module, function))?;
    if stopped.call0()?.is_truthy()? {
        return Ok(None);
    }
    if matches!(mode, "standalone" | "snapshot" | "checkpoint") {
        return callback.call0().map(Some);
    }
    let py = stopped.py();
    let kw = pyo3::types::PyDict::new(py);
    // Preserve keyword order for instrumented feedback and recovery callbacks.
    if mode == "repository" {
        kw.set_item(intern!(py, "repository"), repository)?;
    }
    kw.set_item(intern!(py, "stopped"), stopped)?;
    if !matches!(mode, "stopped" | "repository") {
        kw.set_item(intern!(py, "repository"), repository)?;
    }
    match (mode, extra) {
        ("cursor", Some((cursor, _))) => kw.set_item(intern!(py, "cursor"), cursor)?,
        ("submit", Some((_, submit))) => kw.set_item(intern!(py, "submit"), submit)?,
        ("repository" | "handoff" | "stopped", _) => (),
        _ => return Err(pyo3::exceptions::PyValueError::new_err(mode)),
    }
    callback.call((), Some(&kw)).map(Some)
}

#[cfg(feature = "python")]
#[pyfunction]
fn run_recovery_scan<'py>(
    kind: &str,
    load: &Value<'py>,
    stopped: &Value<'py>,
    repository: &Value<'py>,
    cursor: &Value<'py>,
    submit: &Value<'py>,
) -> PyResult<bool> {
    if stopped.call0()?.is_truthy()? {
        return Ok(false);
    }
    let &scan = PLAN
        .0
        .iter()
        .find(|row| row.0 == kind)
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err(kind.to_owned()))?;
    Ok(invoke_observer(scan, load, stopped, repository, Some((cursor, submit)))?.is_some())
}

#[cfg(feature = "python")]
#[pyfunction]
fn feedback_cycle<'py>(
    stopped: &Value<'py>,
    load: &Value<'py>,
    repository: &Value<'py>,
    recoverable: &Value<'py>,
    warning: &Value<'py>,
    snapshot: &Value<'py>,
) -> PyResult<(bool, Option<Row<'py>>)> {
    use pyo3::types::{IntoPyDict, PyDict};
    let py = stopped.py();
    let status = PyDict::new(py);
    let cancelled = || stopped.call0()?.is_truthy();
    for &scan in &PLAN.1 {
        let (name, _, _, mode) = scan;
        let consume =
            invoke_observer(scan, load, stopped, repository, None).and_then(|row| match row {
                Some(value) if mode == "snapshot" => snapshot.call1((value,)).map(Some),
                other => Ok(other),
            });
        match consume {
            Ok(Some(row)) => status.set_item(name, row)?,
            Ok(None) => return Ok((false, (mode == "checkpoint").then_some(status))),
            Err(exc) if exc.is_instance(py, recoverable) => {
                let code = exc.get_type(py).name()?;
                let row = [("status", intern!(py, "error")), ("error", &code)].into_py_dict(py)?;
                status.set_item(name, row)?;
                warning.call1(("agent %s feedback remains pending (%s)", name, code))?;
            }
            Err(exc) => return Err(exc),
        }
        if matches!(mode, "checkpoint" | "repository") && cancelled()? {
            return Ok((false, Some(status)));
        }
    }
    Ok((true, Some(status)))
}

// Adapt Codex sqlite/busy_retry::retry_when at the fenced write only.
// A missing receipt ends the retry even after an ambiguous commit.
#[cfg(feature = "python")]
#[pyfunction]
fn settle_worker<'py>(
    queue: &Value<'py>,
    claim: (&str, &str, u64),
    outcome: Report<'_>,
    recoverable: &Value<'py>,
    warning: &Value<'py>,
) -> PyResult<Option<Value<'py>>> {
    let py = queue.py();
    let (run, owner, count) = claim;
    let (state, code) = outcome;
    let kwargs = pyo3::types::PyDict::new(py);
    kwargs.set_item("execution_count", count)?;
    kwargs.set_item("error_code", code)?;
    for attempt in 1..=2 {
        match queue.call_method("finish", (run, owner, state), Some(&kwargs)) {
            Ok(receipt) => return Ok(Some(receipt)),
            Err(e) if e.is_instance(py, recoverable) => {
                warning.call1((
                    "queue settlement unavailable for %s (attempt %d, %s)",
                    run,
                    attempt,
                    e.get_type(py).name()?,
                ))?;
            }
            Err(e) => return Err(e),
        }
    }
    Ok(None)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    native_functions!(m; recovery_plan)?;
    m.add_class::<workers::WorkerSlots>()?;
    m.add_class::<workers::DeferredHandoffs>()?;
    native_functions!(m;
        worker_receipt, renewal_delay, valid_claim, owns_lease, dispatch_candidates,
        dispatch_intervals, worker_outcome, feedback_cycle, run_recovery_scan,
        coordinator::host::run_coordinator, coordinator::host::dispatch_workers, settle_worker,
    )
}

#[test]
fn approval_expiry_is_global_and_claims_are_fenced() {
    let due = || Ok::<_, ()>(Some(1));
    assert_eq!(
        candidate("waiting_approval", false, due, || panic!()),
        Ok(Candidate::Approval)
    );
    let hidden = || -> Result<Option<i32>, ()> { panic!("outside requested run") };
    assert_eq!(
        candidate("queued", false, hidden, || panic!()),
        Ok(Candidate::Skip)
    );
    assert_eq!(
        candidate("queued", true, due, || panic!()),
        Ok(Candidate::Ready(1))
    );
    for state in ["claimed", "running"] {
        let ready = |expired| candidate(state, true, due, || Ok(expired));
        assert_eq!(ready(false), Ok(Candidate::Skip));
        assert_eq!(ready(true), Ok(Candidate::Ready(1)));
        assert_eq!(
            live_claim(state, || Ok(true), || Ok(false), || panic!()),
            Ok::<_, ()>(false)
        );
    }
    assert_eq!(renewal_delay(10.0, false, Some(0.25)), 0.25);
    assert_eq!(renewal_delay(0.1, true, Some(-0.1)), 0.02);
}
