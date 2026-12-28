//! Like Codex protocol::EventMsg, validate the declared event variant, not the
//! routing tag supplied by the caller. Payload values and identity stay in place.
use pyo3::exceptions::PyValueError;
use pyo3::types::{PyDict, PyInt, PyString, PyTuple};
use pyo3::{intern, prelude::*};

#[pyfunction]
fn validate_event_payload(
    event: &Bound<'_, PyString>,
    payload: &Bound<'_, PyAny>,
    fields: &Bound<'_, PyTuple>,
    any_of: bool,
) -> PyResult<()> {
    // Membership, not truthiness: null and zero remain valid business values.
    for field in fields.iter_borrowed() {
        if payload.contains(field)? {
            if any_of {
                return Ok(());
            }
        } else if !any_of {
            let field = field.extract::<String>()?;
            return Err(PyValueError::new_err(format!(
                "{event} 缺少必要字段: {field}"
            )));
        }
    }
    if any_of {
        let alternatives = fields.extract::<Vec<String>>()?.join(" 或 ");
        return Err(PyValueError::new_err(format!(
            "{event} 需要 {alternatives}"
        )));
    }
    Ok(())
}

#[pyfunction]
fn resolve_application_domain(service_class_name: &Bound<'_, PyAny>) -> &'static str {
    match service_class_name.extract::<&str>().unwrap_or_default() {
        "ShipmentApplicationService" => "order",
        "ProductImportApplicationService"
        | "UnitProductsImportService"
        | "ProductApplicationService"
        | "MaterialApplicationService" => "product",
        "PrintApplicationService" | "TemplateApplicationService" => "print",
        "OCRApplicationService" => "ocr",
        "CustomerApplicationService"
        | "UserApplicationService"
        | "UserPreferenceApplicationService" => "customer",
        "AuthApplicationService" | "ApprovalService" => "safety",
        _ => "ai_service",
    }
}

// Keep separate probes. A stopped bus takes precedence over backlog, whereas
// the queue is evaluated independently from the rolling drop window.
#[pyfunction]
fn bus_health(
    stats: &Bound<'_, PyDict>,
    drops: Option<(Bound<'_, PyAny>, Bound<'_, PyAny>)>,
) -> PyResult<Option<(&'static str, String)>> {
    let py = stats.py();
    if drops.is_none() && !dict_field!(stats, "running").is_truthy()? {
        return Ok(Some(("unhealthy", "NeuroBus 未运行".into())));
    }
    if let Some(size) = stats.get_item(intern!(py, "queue_size"))? {
        if drops.is_some() && size.gt(8000)? {
            return Ok(Some(("unhealthy", format!("队列严重积压: {size}"))));
        }
        if size.gt(5000)? {
            return Ok(Some(("degraded", format!("队列积压: {size}"))));
        }
    }
    if let Some((recent, total)) = drops {
        if recent.gt(50)? {
            return Ok(Some((
                "degraded",
                format!("事件丢弃过多: {recent}/60s（累计 {total}）"),
            )));
        }
    } else {
        let zero = 0i32.into_pyobject(py)?.into_any();
        let errors = stats
            .get_item(intern!(py, "errors"))?
            .unwrap_or_else(|| zero.clone());
        let processed = stats.get_item(intern!(py, "processed"))?;
        let limit = match &processed {
            Some(value) => value.mul(0.1)?,
            None => 0.1f64.into_pyobject(py)?.into_any(),
        };
        if errors.gt(limit)? {
            return Ok(Some((
                "degraded",
                format!("错误率过高: {errors}/{}", processed.unwrap_or(zero)),
            )));
        }
    }
    // Healthy ticks allocate no diagnostic strings across the language boundary.
    Ok(None)
}

#[pyfunction]
fn feedback_health_reasons(
    feedback: &Bound<'_, PyDict>,
    running: bool,
    age: Option<f64>,
) -> PyResult<Vec<String>> {
    let mut reasons = Vec::new();
    if !running {
        reasons.push("dispatcher_stopped".into());
    } else if let Some(age) = age {
        if age > 90.0 {
            reasons.push("consumer_stalled".into());
        }
    } else {
        reasons.push("consumer_not_observed".into());
    }
    let py = feedback.py();
    for name in ["observations", "learning", "files", "external"] {
        let Some(entry) = feedback.get_item(name)? else {
            continue;
        };
        let Ok(row) = entry.cast::<PyDict>() else {
            continue;
        };
        let status = dict_field!(row, "status");
        if dict_field!(row, "error").is_truthy()?
            || dict_field!(row, "errors").is_truthy()?
            || dict_field!(row, "reason").eq("error")?
            || status.eq("error")?
            || dict_field!(row, "failed").is_truthy()?
        {
            reasons.push(format!("{name}_error"));
        }
        status.hash()?;
        if matches!(
            status.extract::<&str>(),
            Ok("stalled" | "stopped" | "stopping")
        ) {
            reasons.push(format!("{name}_stalled"));
        }
        let mut count = dict_field!(row, "pending");
        if !count.is_truthy()? {
            count = dict_field!(row, "backlog");
        }
        if count.is_truthy()? && py.get_type::<PyInt>().call1((count,))?.gt(100)? {
            reasons.push(format!("{name}_backlog"));
        }
        if status.eq("device_binding_required")? {
            reasons.push("device_binding_required".into());
        }
        if status.eq("blocked")? || dict_field!(row, "blocked").is_truthy()? {
            reasons.push(format!("{name}_blocked"));
        }
        if dict_field!(row, "scope_issues").is_truthy()? {
            reasons.push(format!("{name}_dependency_unavailable"));
        }
        if dict_field!(row, "blocked_missing_routing_decision").is_truthy()?
            || dict_field!(row, "blocked_independent_result_unavailable").is_truthy()?
        {
            reasons.push(format!("{name}_evidence_gap"));
        }
    }
    if dict_field!(feedback, "source_error").is_truthy()? {
        reasons.push("source_discovery_error".into());
    }
    Ok(reasons)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(resolve_application_domain, m)?)?;
    m.add_function(wrap_pyfunction!(bus_health, m)?)?;
    m.add_function(wrap_pyfunction!(feedback_health_reasons, m)?)?;
    m.add_function(wrap_pyfunction!(validate_event_payload, m)?)
}
