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

pub(crate) fn settled_review_available(
    job: &Row<'_>,
    calls: &Row<'_>,
    batch: &str,
    version: &Value<'_>,
    digest: &Value<'_>,
) -> PyResult<bool> {
    for (_, item) in calls.iter() {
        let call = item.cast::<PyDict>()?;
        if settled_review_call(job, call, version)?
            && (batch.is_empty() || dict_field!(call, "verification_batch_id").eq(batch)?)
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

/// A late response may only fill in missing evidence. Unlike a fresh model
/// response, it must agree with every earlier witness, including legacy jobs.
#[pyfunction]
fn original_model_response<'py>(
    call: &Row<'py>,
    terminal: &Value<'py>,
    response_model: &Value<'py>,
    digest: &Value<'py>,
) -> PyResult<Option<Row<'py>>> {
    let Ok(row) = terminal.cast::<PyDict>() else {
        return Ok(None);
    };
    let observed = dict_field!(call, "observed_model");
    let id = dict_field!(call, "provider_response_id");
    if !dict_field!(row, "model").eq(response_model)?
        || !(observed.is_none() || observed.eq("")? || observed.eq(response_model)?)
        || !matches!(
            dict_field!(row, "status").extract::<&str>(),
            Ok("completed" | "failed" | "incomplete")
        )
        || dict_field!(row, "fallback_used").is_truthy()?
        || dict_field!(row, "_fallback_used").is_truthy()?
        || (id.is_truthy()? && !dict_field!(row, "id").eq(id)?)
    {
        return Ok(None);
    }
    let stamp = digest.call1((row,))?;
    for (key, raw) in [
        ("provider_response_digest", false),
        ("reconciled_response", true),
        ("verification_response", true),
        ("verification_response_digest", false),
        ("inventory_response", true),
        ("inventory_response_digest", false),
    ] {
        if let Some(value) = call.get_item(key)? {
            let expected = if raw { digest.call1((value,))? } else { value };
            if !expected.eq(&stamp)? {
                return Ok(None);
            }
        }
    }
    Ok(Some(row.clone()))
}

#[pyfunction]
fn missing_reconciled_inventory_response(call: &Row<'_>) -> PyResult<bool> {
    Ok(text(call, "state", "completed")?
        && text(call, "purpose", "execution")?
        && dict_field!(call, "inventory_job_id").is_truthy()?
        && child(call, "reconciled_response")?.is_some()
        && !call.contains("inventory_response")?
        && !call.contains("inventory_response_digest")?)
}

/// Like Codex select_input_compaction, resume only at the current complete
/// boundary. XCAGI requires a matching job generation, phase and input.
#[pyfunction]
fn checkpoint_matches(
    job: &Row<'_>,
    runtime: &Row<'_>,
    call: &Row<'_>,
    version: &Value<'_>,
) -> PyResult<bool> {
    if text(call, "purpose", "verification")? {
        let batch = dict_field!(job, "batch_checkpoint");
        let index = if let Ok(saved) = batch.cast::<PyDict>() {
            let reports = dict_field!(saved, "reports");
            let n = if reports.is_truthy()? {
                reports.len()?
            } else {
                0
            };
            format!("batch-{n}").into_pyobject(job.py())?.into_any()
        } else {
            job.py().None().into_bound(job.py())
        };
        if !dict_field!(call, "verification_batch_id").eq(&index)? {
            return Ok(false);
        }
        let progress = dict_field!(job, "progress");
        let progress_id = if progress.is_truthy()? {
            crate::agent_turn::read_field(&progress, pyo3::intern!(job.py(), "batch_id").as_any())?
        } else {
            job.py().None().into_bound(job.py())
        };
        if !progress_id.eq(index)? || !crate::agent_turn::native_terminal_observed(runtime)? {
            return Ok(false);
        }
        let state = dict_field!(job, "state");
        state.hash()?;
        Ok((state.eq("pending")? || state.eq("running")?)
            && dict_field!(job, "generation").eq(dict_field!(runtime, "generation"))?
            && matches_review(job, call, false)?
            && dict_field!(job, "version").eq(version)?
            && dict_field!(call, "verification_version").eq(version)?
            && dict_field!(job, "job_id").is_truthy()?
            && dict_field!(job, "input_digest").is_truthy()?)
    } else {
        let phase = dict_field!(job, "phase");
        let phase = if let Some(batch) = job.get_item("batch")? {
            format!("{phase}:{batch}")
                .into_pyobject(job.py())?
                .into_any()
        } else {
            phase
        };
        Ok(text(call, "purpose", "execution")?
            && !dict_field!(runtime, "runtime_attempt").is_truthy()?
            && !dict_field!(runtime, "thread_id").is_truthy()?
            && text(job, "state", "running")?
            && dict_field!(job, "generation").eq(dict_field!(runtime, "generation"))?
            && dict_field!(job, "job_id").is_truthy()?
            && dict_field!(call, "inventory_job_id").eq(dict_field!(job, "job_id"))?
            && phase.is_truthy()?
            && dict_field!(call, "inventory_phase").eq(phase)?
            && dict_field!(job, "request_digest").is_truthy()?
            && dict_field!(call, "inventory_request_digest")
                .eq(dict_field!(job, "request_digest"))?)
    }
}

#[pyfunction]
fn settled_checkpoint(call: &Row<'_>, kind: &str, digest: &Value<'_>) -> PyResult<bool> {
    if !text(call, "state", "completed")? || !flag(call, "model_identity_verified", true)? {
        return Ok(false);
    }
    let Some(raw) = child(call, "reconciled_response")? else {
        return Ok(false);
    };
    let (body, stamp) = match kind {
        "verification" => (
            dict_field!(call, "verification_response"),
            dict_field!(call, "verification_response_digest"),
        ),
        "inventory" => (
            dict_field!(call, "inventory_response"),
            dict_field!(call, "inventory_response_digest"),
        ),
        _ => return Ok(false),
    };
    Ok(body.eq(&raw)? && stamp.eq(digest.call1((raw,))?)?)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(original_model_response, m)?)?;
    m.add_function(wrap_pyfunction!(missing_reconciled_inventory_response, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_matches, m)?)?;
    m.add_function(wrap_pyfunction!(settled_checkpoint, m)?)?;
    m.add_function(wrap_pyfunction!(segment_proof_error, m)?)?;
    m.add_function(wrap_pyfunction!(replay_review_call, m)?)?;
    m.add_function(wrap_pyfunction!(unique_unknown_request, m)?)?;
    m.add_class::<InventoryLedger>()?;
    m.add_function(wrap_pyfunction!(inventory_request_allowed, m)?)
}
