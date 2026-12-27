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

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<InventoryLedger>()?;
    m.add_function(wrap_pyfunction!(inventory_request_allowed, m)?)
}
