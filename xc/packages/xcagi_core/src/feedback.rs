//! A Codex ResponseItem is not evidence of a successful business run.
//! Bind historical reviews to a single original execution route, before scoring.
use crate::goal_admission::{review_response, settled_review_call};
use crate::verification::{child, flag, text, Row};
use pyo3::{
    prelude::*,
    types::{PyDict, PyList, PySet, PyString},
};

type Value<'py> = Bound<'py, PyAny>;
type Evidence<'py> = (Value<'py>, bool, bool, Row<'py>);

/// One bounded pass over the SQL model ledger. Keep original response objects
/// and use the host digest, including its exact JSON number representation.
#[pyfunction]
fn feedback_evidence<'py>(
    runtime: &Row<'py>,
    job: &Row<'py>,
    report: &Row<'py>,
    status: &str,
    inventory: &Value<'py>,
    version: &Value<'py>,
    digest: &Value<'py>,
) -> PyResult<Option<Evidence<'py>>> {
    let Some(requests) = child(runtime, "model_requests")? else {
        return Ok(None);
    };
    if !(1..=1000).contains(&requests.len())
        || dict_field!(runtime, "coordinator_active").is_truthy()?
        || dict_field!(runtime, "model_reconciliation_required").is_truthy()?
        || !job.contains("job_id")?
        || !job.contains("input_digest")?
    {
        return Ok(None);
    }
    let positive = match status {
        "completed" if text(report, "status", "verified")? => true,
        "blocked" if text(report, "status", "needs_work")? => false,
        _ => return Ok(None),
    };
    if !dict_field!(job, "state").eq(dict_field!(report, "status"))?
        || !flag(report, "accepted", positive)?
        || !dict_field!(report, "verifier_version").eq(version)?
        || !dict_field!(job, "report_digest").eq(dict_field!(report, "report_digest"))?
    {
        return Ok(None);
    }
    let before = dict_field!(job, "model_requests_before");
    let before = before.cast::<PyList>()?;
    if !before.iter().all(|v| v.is_instance_of::<PyString>()) {
        return Ok(None);
    }
    let original = PySet::new(runtime.py(), before.iter())?;
    let verified = pyo3::types::PyBool::new(runtime.py(), true);
    let responses = PyDict::new(runtime.py());
    let mut route: Option<Value> = None;
    let mut inventory_seen = false;
    for (key, call) in requests.iter() {
        let call = call.cast::<PyDict>()?;
        let purpose = dict_field!(call, "purpose");
        let state = dict_field!(call, "state");
        let (execution, completed) = match (purpose.extract::<&str>(), state.extract::<&str>()) {
            (Ok(p @ ("execution" | "verification")), Ok(s @ ("completed" | "failed"))) => {
                (p == "execution", s == "completed")
            }
            _ => return Ok(None),
        };
        let frozen = call.get_item(pyo3::intern!(runtime.py(), "inventory_job_id"))?;
        if (execution || frozen.is_some()) && !original.contains(&key)? {
            return Ok(None);
        }
        if let Some(id) = frozen {
            if !id.eq(inventory.get_item("job_id")?)? {
                return Ok(None);
            }
            inventory_seen = true;
        } else if execution {
            let gateway = dict_field!(call, "gateway_kind");
            let qualified = match gateway.extract::<&str>() {
                Ok("responses") => true,
                Ok("market" | "litellm") => {
                    dict_field!(call, "gateway_attempts_verified").is(verified)
                }
                _ => false,
            };
            let id = dict_field!(call, "route_identity");
            if !completed
                || !qualified
                || !dict_field!(call, "model_identity_verified").is(verified)
                || !id.is_instance_of::<PyString>()
                || !id.is_truthy()?
                || !route.get_or_insert(id.clone()).eq(&id)?
            {
                return Ok(None);
            }
        }
        if !execution && completed && settled_review_call(job, call, version)? {
            let Some(raw) = review_response(call, digest)? else {
                return Ok(None);
            };
            let id = dict_field!(&raw, "id");
            if !id.is_instance_of::<PyString>() || !id.is_truthy()? || responses.contains(&id)? {
                return Ok(None);
            }
            responses.set_item(id, raw)?;
        }
    }
    let Some(route) = route else { return Ok(None) };
    let attempts = dict_field!(report, "attempts");
    let attempts = attempts.cast::<PyList>()?;
    if attempts.is_empty() || !attempts.iter().all(|a| a.is_instance_of::<PyDict>()) {
        return Ok(None);
    }
    let last = attempts
        .get_item(attempts.len() - 1)?
        .cast_into::<PyDict>()?;
    if !text(&last, "state", "reviewed")? || !text(&last, "response_status", "completed")? {
        return Ok(None);
    }
    let raw = responses.get_item(dict_field!(&last, "response_id"))?;
    let Some(raw) = raw else { return Ok(None) };
    Ok(Some((route, positive, inventory_seen, raw.cast_into()?)))
}

/// Only complete, authorized observations enter the denominator. An empty
/// history must stay distinct from a model that failed every reviewed task.
#[pyfunction]
fn feedback_rates<'py>(samples: &Row<'py>) -> PyResult<Row<'py>> {
    let result = PyDict::new(samples.py());
    for (route, flags) in samples {
        let flags = flags.cast::<PyList>()?;
        let count = flags.len();
        let passed = flags
            .iter()
            .filter(|v| v.is(pyo3::types::PyBool::new(samples.py(), true)))
            .count();
        let row = PyDict::new(samples.py());
        row.set_item("samples", count)?;
        row.set_item(
            "pass_rate",
            (count > 0).then(|| passed as f64 / count as f64),
        )?;
        row.set_item("observed", count > 0)?;
        result.set_item(route, row)?;
    }
    Ok(result)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(feedback_rates, m)?)?;
    m.add_function(wrap_pyfunction!(feedback_evidence, m)?)
}
