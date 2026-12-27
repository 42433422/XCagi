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
) -> PyResult<(Bound<'py, PyList>, Vec<Value<'py>>)> {
    let py = rows.py();
    let approvals = PyList::empty(py);
    let selected = PyList::empty(py);
    let scoped = wanted.is_truthy()?;
    for (index, (_, row)) in rows.iter().enumerate() {
        let state = row.getattr(intern!(py, "state"))?;
        let recovered = match state.extract::<&str>().ok() {
            Some("waiting_approval") => {
                approvals.append(row)?;
                continue;
            }
            Some("queued") => false,
            Some(s) if leased(s) => true,
            _ => continue,
        };
        if scoped && !row.getattr(intern!(py, "run_id"))?.eq(wanted)?
            || !tenant.is_none() && !row.getattr(intern!(py, "tenant_id"))?.eq(tenant)?
        {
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
        // Keep arbitrary Python integers and Unicode ordering, including ties.
        selected.append((
            row.getattr(intern!(py, "priority"))?,
            available,
            row.getattr(intern!(py, "created_at"))?,
            row.getattr(intern!(py, "run_id"))?,
            index,
            row,
        ))?;
    }
    selected.sort()?;
    let candidates = selected
        .iter()
        .map(|entry| entry.get_item(5))
        .collect::<PyResult<_>>()?;
    Ok((approvals, candidates))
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
