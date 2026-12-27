//! Replay one original inventory job, in the spirit of Codex's
//! rollout_reconstruction: never fall back to an older settled response.
//! The host still checks canonical bytes, goal ownership and SQL call IDs.
use crate::verification::{child, flag, text, Row};
use pyo3::{
    prelude::*,
    types::{PyDict, PyInt, PyList},
};
use std::collections::HashMap;

type Call = (Py<PyAny>, Py<PyDict>, bool);

#[derive(Default)]
struct Phase {
    pending: bool,
    completed: Vec<Call>,
    failed: Vec<Py<PyAny>>,
}

#[pyclass(frozen, module = "xcagi_core")]
struct InventoryLedger {
    phases: HashMap<String, Phase>,
    #[pyo3(get)]
    foreign: bool,
    settled: bool,
}

fn metered(row: &Row<'_>) -> PyResult<bool> {
    let cost = dict_field!(row, "cost_units");
    Ok(cost.is_exact_instance_of::<PyInt>() && cost.ge(0)? && child(row, "usage")?.is_some())
}

#[pymethods]
impl InventoryLedger {
    #[new]
    fn new(rows: &Row<'_>, job_id: &Bound<'_, PyAny>) -> PyResult<Self> {
        let mut phases = HashMap::<String, Phase>::new();
        let (mut foreign, mut settled) = (false, true);
        for (key, row) in rows.iter() {
            let row = row.cast_into::<PyDict>()?;
            if !dict_field!(&row, "inventory_job_id").eq(job_id)? {
                foreign = true;
                continue;
            }
            let state = dict_field!(&row, "state");
            let status = state.extract::<&str>().unwrap_or_default();
            let accounted = matches!(status, "failed" | "completed") && metered(&row)?;
            settled &= accounted;
            let Ok(name) = dict_field!(&row, "inventory_phase").extract::<String>() else {
                continue;
            };
            let phase = phases.entry(name).or_default();
            match status {
                "reserved" | "unknown" => phase.pending = true,
                "completed" => phase
                    .completed
                    .push((key.unbind(), row.unbind(), accounted)),
                "failed" if accounted => phase.failed.push(key.unbind()),
                _ => {}
            }
        }
        Ok(Self {
            phases,
            foreign,
            settled,
        })
    }

    fn recoverable(&self, job: &Row<'_>, metadata: &Row<'_>) -> PyResult<bool> {
        let generation = dict_field!(job, "generation");
        let attempts = dict_field!(job, "recovery_count");
        let frozen = text(job, "state", "frozen")?;
        Ok(!self.foreign
            && (frozen || (self.settled && text(job, "state", "running")?))
            && generation.is_exact_instance_of::<PyInt>()
            && generation.eq(dict_field!(metadata, "generation"))?
            && attempts.is_exact_instance_of::<PyInt>()
            && attempts.ge(0)?
            && attempts.lt(3)?
            && !dict_field!(metadata, "model_reconciliation_required").is_truthy()?)
    }

    fn original(&self, py: Python<'_>, name: &str) -> PyResult<Option<Call>> {
        use pyo3::exceptions::{PyBlockingIOError, PyValueError};
        let Some(phase) = self.phases.get(name) else {
            return Ok(None);
        };
        if phase.pending {
            return Err(PyBlockingIOError::new_err("pending"));
        }
        match phase.completed.as_slice() {
            [] => Ok(None),
            [(id, row, paid)] => Ok(Some((id.clone_ref(py), row.clone_ref(py), *paid))),
            _ => Err(PyValueError::new_err("duplicate")),
        }
    }

    fn safe_failures(&self, py: Python<'_>, names: Vec<String>) -> Vec<Py<PyAny>> {
        names
            .iter()
            .filter_map(|n| self.phases.get(n))
            .flat_map(|phase| &phase.failed)
            .map(|key| key.clone_ref(py))
            .collect()
    }
}

#[pyfunction]
fn inventory_request_allowed(
    job: &Row<'_>,
    metadata: &Row<'_>,
    body: &Row<'_>,
    job_id: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    if !text(metadata, "active_phase", "goal_inventory")?
        || !text(job, "state", "running")?
        || !dict_field!(job, "generation").eq(dict_field!(metadata, "generation"))?
        || !dict_field!(job, "job_id").eq(job_id)?
        || !(text(job, "phase", "extract")? || text(job, "phase", "review")?)
    {
        return Ok(false);
    }
    for (key, value) in body.iter() {
        let allowed = match key.extract::<&str>().ok() {
            Some("input" | "model" | "max_output_tokens") => true,
            Some("tools") => value.is_none() || value.cast::<PyList>().is_ok_and(|v| v.is_empty()),
            Some(k @ ("store" | "stream" | "disable_fallbacks")) => {
                flag(body, k, k == "disable_fallbacks")?
            }
            Some("num_retries") => value.is_exact_instance_of::<PyInt>() && value.eq(0)?,
            _ => false,
        };
        if !allowed {
            return Ok(false);
        }
    }
    Ok(true)
}

// Review bytes use the same canonical serialization as the signed host record.
fn matches_review(job: &Row<'_>, call: &Row<'_>, required: bool) -> PyResult<bool> {
    // Legacy replay requires both identifiers on the original job.
    let field = |name: &str| {
        if required {
            job.as_any().get_item(name)
        } else {
            Ok(job
                .get_item(name)?
                .unwrap_or_else(|| job.py().None().into_bound(job.py())))
        }
    };
    Ok(
        dict_field!(call, "verification_job_id").eq(field("job_id")?)?
            && dict_field!(call, "verification_input_digest").eq(field("input_digest")?)?,
    )
}

pub(crate) fn settled_review_call(
    job: &Row<'_>,
    call: &Row<'_>,
    version: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    Ok(dict_field!(call, "purpose").eq("verification")?
        && dict_field!(call, "state").eq("completed")?
        && matches_review(job, call, false)?
        && dict_field!(call, "verification_version").eq(version)?)
}

pub(crate) fn review_response<'py>(
    call: &Row<'py>,
    digest: &Bound<'py, PyAny>,
) -> PyResult<Option<Row<'py>>> {
    if let Some(raw) = child(call, "verification_response")? {
        if dict_field!(call, "verification_response_digest").eq(digest.call1((&raw,))?)? {
            return Ok(Some(raw));
        }
    }
    Ok(None)
}

type Value<'py> = Bound<'py, PyAny>;

/// Each segment must have one settled SQL original. Compare full payloads even
/// when the stored digest matches. The index lives only for this snapshot.
#[pyfunction]
fn segment_proof_error(
    job: &Row<'_>,
    calls: &Row<'_>,
    segments: &Bound<'_, PyList>,
    version: &Value<'_>,
    digest: &Value<'_>,
    restoring: bool,
) -> PyResult<&'static str> {
    use pyo3::types::{PySet, PyString};
    let mut originals: HashMap<String, Vec<_>> = HashMap::new();
    for (key, item) in calls.iter() {
        let Ok(call) = item.cast::<PyDict>() else {
            continue;
        };
        if !settled_review_call(job, call, version)? {
            continue;
        }
        if let Ok(stamp) = dict_field!(call, "verification_response_digest").extract::<String>() {
            originals
                .entry(stamp)
                .or_default()
                .push((key, dict_field!(call, "verification_response")));
        }
    }
    let seen = PySet::empty(job.py())?;
    let ids = PySet::empty(job.py())?;
    for item in segments.iter() {
        let Ok(row) = item.cast::<PyDict>() else {
            return Ok("shape");
        };
        let Some(raw) = child(row, "response")? else {
            return Ok("shape");
        };
        let stamp = digest.call1((&raw,))?;
        let intact = dict_field!(row, "digest").eq(&stamp)?;
        if restoring && (row.len() != 2 || !intact) {
            return Ok("shape");
        }
        let id = dict_field!(&raw, "id");
        if !id.is_instance_of::<PyString>() || !id.is_truthy()? {
            return Ok("id");
        }
        let mut found = None;
        if let Some(rows) = originals.get(stamp.extract::<&str>()?) {
            for (key, response) in rows {
                if response.eq(&raw)? && found.replace(key).is_some() {
                    return Ok("proof");
                }
            }
        }
        let Some(key) = found else { return Ok("proof") };
        if !intact || seen.contains(key)? || ids.contains(&id)? {
            return Ok("proof");
        }
        seen.add(key)?;
        ids.add(id)?;
    }
    Ok("")
}

#[pyfunction]
fn settled_review_available(
    job: &Row<'_>,
    calls: &Row<'_>,
    batch: &Value<'_>,
    version: &Value<'_>,
    digest: &Value<'_>,
) -> PyResult<bool> {
    let batched = batch.is_truthy()?;
    for (_, item) in calls.iter() {
        let call = item.cast::<PyDict>()?;
        if settled_review_call(job, call, version)?
            && (!batched || dict_field!(call, "verification_batch_id").eq(batch)?)
            && review_response(call, digest)?.is_some()
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Codex reconstruct_rollout scans newest first. Queued XCAGI recovery
/// instead pins the exact SQL request, identity and reconciled response.
#[pyfunction]
fn replay_review_call<'py>(
    job: &Row<'py>,
    calls: &Row<'py>,
    batch: &Value<'py>,
    version: &Value<'py>,
    digest: &Value<'py>,
    checkpoint: &Value<'py>,
) -> PyResult<Option<Row<'py>>> {
    let pinned = !checkpoint.is_none();
    let eligible = |item: Value<'py>| -> PyResult<Option<Row<'py>>> {
        let call = item.cast::<PyDict>()?;
        if !text(call, "state", "completed")? || child(call, "verification_response")?.is_none() {
            return Ok(None);
        }
        if !matches_review(job, call, true)?
            || ((pinned || !batch.is_none())
                && !dict_field!(call, "verification_batch_id").eq(batch)?)
        {
            return Ok(None);
        }
        let Some(raw) = review_response(call, digest)? else {
            return Ok(None);
        };
        if pinned
            && (!text(call, "purpose", "verification")?
                || !dict_field!(call, "verification_version").eq(version)?
                || !flag(call, "model_identity_verified", true)?
                || !dict_field!(call, "reconciled_response").eq(raw)?)
        {
            return Ok(None);
        }
        Ok(Some(call.clone()))
    };
    if pinned {
        return match calls.get_item(checkpoint)? {
            Some(item) if item.is_truthy()? => eligible(item),
            _ => Ok(None),
        };
    }
    for item in calls
        .call_method0("values")?
        .call_method0("__reversed__")?
        .try_iter()?
    {
        if let Some(row) = eligible(item?)? {
            return Ok(Some(row));
        }
    }
    Ok(None)
}

#[pyfunction]
fn unique_unknown_request<'py>(calls: &Value<'py>) -> PyResult<Option<Value<'py>>> {
    let Ok(rows) = calls.cast::<PyDict>() else {
        return Ok(None);
    };
    let mut found = None;
    for (key, item) in rows.iter() {
        let Ok(row) = item.cast::<PyDict>() else {
            return Ok(None);
        };
        let state = dict_field!(row, "state");
        state.hash()?;
        match state.extract::<&str>().ok() {
            Some("completed" | "failed") => (),
            Some("unknown") if found.is_none() => found = Some(key),
            _ => return Ok(None),
        }
    }
    Ok(found)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(segment_proof_error, m)?)?;
    m.add_function(wrap_pyfunction!(settled_review_available, m)?)?;
    m.add_function(wrap_pyfunction!(replay_review_call, m)?)?;
    m.add_function(wrap_pyfunction!(unique_unknown_request, m)?)?;
    m.add_class::<InventoryLedger>()?;
    m.add_function(wrap_pyfunction!(inventory_request_allowed, m)?)
}
