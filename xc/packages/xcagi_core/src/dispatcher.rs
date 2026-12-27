//! Like Codex stage-one jobs, only expired leases may be reclaimed. XCAGI
//! also binds the current worker generation and tenant before any write.
use crate::{task::task_state, verification::Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyInt, PyList},
};

type Value<'py> = Bound<'py, PyAny>;

#[pyfunction]
fn valid_claim(owner: &Value<'_>, count: &Value<'_>) -> PyResult<bool> {
    Ok(owner.is_truthy()? && count.is_exact_instance_of::<PyInt>() && count.gt(0)?)
}

fn leased(state: &str) -> bool {
    task_state("execution", state) == Some("running")
}

#[pyfunction]
fn owns_lease(
    row: &Value<'_>,
    owner: &Value<'_>,
    count: &Value<'_>,
    now: &Value<'_>,
) -> PyResult<bool> {
    if !valid_claim(owner, count)?
        || !row.getattr("state")?.extract::<&str>().is_ok_and(leased)
        || !row.getattr("lease_owner")?.eq(owner)?
        || !row.getattr("execution_count")?.eq(count)?
    {
        return Ok(false);
    }
    let expiry = row.getattr("lease_expires_at")?;
    Ok(expiry.is_truthy()? && expiry.gt(now)?)
}

// Approvals are observed globally, even for a targeted claim. They can
// only expire to rejection, so they can never join this poll's candidates.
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
        let recovered = match state.extract::<&str>() {
            Ok("waiting_approval") => {
                approvals.append(row)?;
                continue;
            }
            _ if target.as_ref().is_some_and(|v| !v.is(&row)) => continue,
            Ok("queued") => false,
            Ok(s) if leased(s) => true,
            _ => continue,
        };
        if !tenant.is_none() && !row.getattr(intern!(py, "tenant_id"))?.eq(tenant)? {
            continue;
        }
        let available = row.getattr(intern!(py, "available_at"))?;
        if !available.le(now)? {
            continue;
        }
        if recovered {
            let expiry = row.getattr(intern!(py, "lease_expires_at"))?;
            if !expiry.is_truthy()? || !expiry.le(now)? {
                continue;
            }
        }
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

/// A renewal must come no later than halfway through the shortest lease.
#[pyfunction]
fn dispatch_intervals(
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

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(valid_claim, m)?)?;
    m.add_function(wrap_pyfunction!(owns_lease, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_candidates, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_intervals, m)?)
}
