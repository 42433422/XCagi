//! Like Codex protocol::EventMsg, validate the declared event variant, not the
//! routing tag supplied by the caller. Payload values and identity stay in place.
use crate::outcomes::Receipt;
use std::fmt::Display;

/// Only task labels may come from a desktop observation. The authenticated
/// host supplies both actor identities and the trust level.
#[rustfmt::skip]
pub const OBSERVED_CONTEXT_KEYS: [&str; 8] = [
    "tenant_id", "task_id", "conversation_id", "session_id", "task_title",
    "workspace_id", "workspace_path", "workspace_isolation",
];

/// Codex record_multi_agent_spawn_failure records bounded classifications
/// alongside correlation IDs. XCAGI also records the persistence fence verdict.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
#[rustfmt::skip]
pub fn transition_reason<'a>(
    initial: bool, reconciled: bool, reported: &'a str, cause: Option<&'a str>,
) -> (&'a str, Option<&'a str>, &'a str) {
    let event = cause.map(|kind| match kind {
        "run.created" | "run.started" | "run.completed" | "run.failed" | "run.cancelled"
        | "run.paused" | "run.clarification_resumed" | "run.retrying" | "run.interrupted"
        | "run.waiting_user" | "runtime.xiaox.started" | "runtime.xiaox.finished"
        | "tool.failed" | "tool.completed" | "approval.requested" | "approval.resolved"
        | "workflow.graph_rejected" | "planner.blocked" => kind,
        _ => "other",
    });
    let code = match reported {
        "agent_run_internal_error" | "agent_run_failed" | "agent_phase_failed"
        | "agent_phase_cancelled" | "interrupted_by_restart" if cause.is_some() => reported,
        _ => "",
    };
    let reason = match event {
        _ if reconciled => "persistence_evidence_reconciled",
        _ if !code.is_empty() => code,
        Some("other") => "event_reference",
        Some(label) => label,
        None if initial => "initial_persistence",
        None => "reason_not_recorded",
    };
    (reason, event, code)
}

#[derive(Debug, PartialEq)]
pub enum Missing {
    Field(usize),
    Alternatives,
}

/// Probe declared fields lazily. Null and zero count as present.
pub fn missing_field<E>(
    presence: impl IntoIterator<Item = Result<bool, E>>,
    any_of: bool,
) -> Result<Option<Missing>, E> {
    for (i, found) in presence.into_iter().enumerate() {
        if found? == any_of {
            return Ok((!any_of).then_some(Missing::Field(i)));
        }
    }
    Ok(any_of.then_some(Missing::Alternatives))
}

pub fn resolve_application_domain(service_class_name: &str) -> &'static str {
    match service_class_name {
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

pub type Issue = (&'static str, String);
pub fn bus_health(
    running: bool,
    queue_size: u64,
    errors: u64,
    processed: u64,
    drops: Option<(u64, u64)>,
) -> Option<Issue> {
    inspect(
        || Ok(Some(queue_size)),
        drops,
        || Ok::<_, std::convert::Infallible>(running),
        |n, limit| Ok(*n > limit),
        |rate| Ok((errors as f64 > processed as f64 * rate).then_some((errors, processed))),
    )
    .unwrap()
}

// Keep Python's arbitrary-precision comparisons and numeric exceptions lazy.
fn inspect<T: Display, E>(
    queue: impl FnOnce() -> Result<Option<T>, E>,
    drops: Option<(T, T)>,
    running: impl FnOnce() -> Result<bool, E>,
    above: impl Fn(&T, u64) -> Result<bool, E>,
    excessive: impl FnOnce(f64) -> Result<Option<(T, T)>, E>,
) -> Result<Option<Issue>, E> {
    if drops.is_none() && !running()? {
        return Ok(Some(("unhealthy", "NeuroBus 未运行".into())));
    }
    if let Some(size) = queue()? {
        if drops.is_some() && above(&size, 8000)? {
            return Ok(Some(("unhealthy", format!("队列严重积压: {size}"))));
        }
        if above(&size, 5000)? {
            return Ok(Some(("degraded", format!("队列积压: {size}"))));
        }
    }
    if let Some((recent, total)) = drops {
        if above(&recent, 50)? {
            return Ok(Some((
                "degraded",
                format!("事件丢弃过多: {recent}/60s（累计 {total}）"),
            )));
        }
    } else if let Some((errors, processed)) = excessive(0.1)? {
        return Ok(Some((
            "degraded",
            format!("错误率过高: {errors}/{processed}"),
        )));
    }
    Ok(None)
}

pub fn feedback_health_reasons<V: Receipt>(
    feedback: &V,
    running: bool,
    age: Option<f64>,
    backlog: impl Fn(V, u64) -> Result<bool, V::Error>,
) -> Result<Vec<String>, V::Error> {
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
    for name in ["observations", "learning", "files", "external"] {
        let Some(row) = feedback.get(name)?.filter(|v| v.is_object()) else {
            continue;
        };
        let status = row.field("status")?;
        if row.marked("error")?
            || row.marked("errors")?
            || row.field("reason")?.equals("error")?
            || status.equals("error")?
            || row.marked("failed")?
        {
            reasons.push(format!("{name}_error"));
        }
        status.hash_check()?;
        if matches!(status.string(), Some("stalled" | "stopped" | "stopping")) {
            reasons.push(format!("{name}_stalled"));
        }
        let mut count = row.field("pending")?;
        if !count.truthy()? {
            count = row.field("backlog")?;
        }
        if count.truthy()? && backlog(count, 100)? {
            reasons.push(format!("{name}_backlog"));
        }
        if status.equals("device_binding_required")? {
            reasons.push("device_binding_required".into());
        }
        if status.equals("blocked")? || row.marked("blocked")? {
            reasons.push(format!("{name}_blocked"));
        }
        if row.marked("scope_issues")? {
            reasons.push(format!("{name}_dependency_unavailable"));
        }
        if row.marked("blocked_missing_routing_decision")?
            || row.marked("blocked_independent_result_unavailable")?
        {
            reasons.push(format!("{name}_evidence_gap"));
        }
    }
    if feedback.marked("source_error")? {
        reasons.push("source_discovery_error".into());
    }
    Ok(reasons)
}

/// As in Codex agent/control/delivery.rs, authors and recipients are distinct.
/// Failure publishers may put the author into both legacy identity fields.
pub fn receives<V: Receipt>(
    failed: bool,
    data: &V,
    employee: &V,
    clean: impl Fn(V) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    let origin = clean(data.field("origin_employee_id")?)?;
    let mut target = data.field("employee_id")?;
    if !target.truthy()? {
        target = data.field("target_employee")?;
    }
    target = clean(target)?;
    if failed {
        if data.no("retryable")? || origin.same(employee)? {
            return Ok(false);
        }
        let explicit = clean(data.field("target_employee")?)?;
        if explicit.truthy()? {
            return explicit.same(employee);
        }
        if origin.truthy()? && target.same(&origin)? {
            return Ok(true);
        }
    }
    Ok(!target.truthy()? || target.same(employee)?)
}

/// A terminal usage receipt replaces a reservation, never the other way round.
/// An invalid reservation cannot be redeemed even with a valid usage record.
pub fn repair_charge<V: Receipt + crate::context::Meter>(
    request: &V,
) -> Result<Option<V::Count>, V::Error> {
    let Some(reserved) = request.field("patch_token_reservation")?.count(1)? else {
        return Ok(None);
    };
    let usage = request.field("usage")?;
    if usage.is_object() {
        let state = request.field("state")?;
        state.hash_check()?;
        if matches!(state.string(), Some("completed" | "failed")) {
            return usage.field("total_tokens")?.count(0);
        }
    }
    Ok(Some(reserved))
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::Missing;
    use pyo3::exceptions::PyValueError;
    use pyo3::types::{PyDict, PyInt, PyString, PyTuple};
    use pyo3::{intern, prelude::*};
    type Value<'a> = Bound<'a, PyAny>;
    #[pyfunction]
    fn employee_event_recipient<'py>(
        failed: bool,
        data: &Value<'py>,
        employee: &Value<'py>,
    ) -> PyResult<bool> {
        super::receives(failed, data, employee, |v| {
            if v.is_truthy()? {
                v.str()?.call_method0(intern!(v.py(), "strip"))
            } else {
                Ok(intern!(v.py(), "").clone().into_any())
            }
        })
    }

    #[pyfunction]
    fn event_model_budget_remaining<'py>(
        mut limit: Value<'py>,
        requests: &Bound<'py, PyDict>,
    ) -> PyResult<Value<'py>> {
        for (_, request) in requests.iter() {
            let charge = super::repair_charge(&request)?
                .ok_or_else(|| PyValueError::new_err("employee_event_budget_unverified"))?;
            limit = limit.sub(charge)?;
        }
        if limit.gt(0)? {
            Ok(limit)
        } else {
            Ok(0i32.into_pyobject(requests.py())?.into_any())
        }
    }

    #[pyfunction]
    fn trigger_limits<'py>(
        policy: &Value<'py>,
        sla: &Value<'py>,
    ) -> PyResult<(Value<'py>, Value<'py>, bool)> {
        use crate::context::{Meter, View};
        let invalid = || PyValueError::new_err("employee_event_budget_invalid");
        if !policy.is_object() {
            return Err(invalid());
        }
        let read = |key| match policy.get(key)? {
            Some(value) => value.count(0)?.ok_or_else(invalid),
            None => Ok(0i32.into_pyobject(policy.py())?.into_any()),
        };
        let escalate = match sla.get("escalate_to_human")? {
            Some(v) if v.is_exact_instance_of::<pyo3::types::PyBool>() => v.is_truthy()?,
            Some(_) => return Err(invalid()),
            None => false,
        };
        Ok((
            read("max_patch_budget_tokens")?,
            read("max_patch_steps")?,
            escalate,
        ))
    }

    #[pyfunction]
    fn validate_event_payload(
        event: &Bound<'_, PyString>,
        payload: &Bound<'_, PyAny>,
        fields: &Bound<'_, PyTuple>,
        any_of: bool,
    ) -> PyResult<()> {
        let presence = fields.iter_borrowed().map(|field| payload.contains(field));
        let message = match super::missing_field(presence, any_of)? {
            None => return Ok(()),
            Some(Missing::Field(i)) => {
                let field = fields.get_item(i)?.extract::<String>()?;
                format!("{event} 缺少必要字段: {field}")
            }
            Some(Missing::Alternatives) => {
                let alternatives = fields.extract::<Vec<String>>()?.join(" 或 ");
                format!("{event} 需要 {alternatives}")
            }
        };
        Err(PyValueError::new_err(message))
    }

    #[pyfunction]
    fn resolve_application_domain(service_class_name: &Bound<'_, PyAny>) -> &'static str {
        super::resolve_application_domain(service_class_name.extract::<&str>().unwrap_or_default())
    }

    #[pyfunction]
    fn bus_health<'py>(
        stats: &Bound<'py, PyDict>,
        drops: Option<(Bound<'py, PyAny>, Bound<'py, PyAny>)>,
    ) -> PyResult<Option<super::Issue>> {
        let py = stats.py();
        super::inspect(
            || stats.get_item(intern!(py, "queue_size")),
            drops,
            || dict_field!(stats, "running").is_truthy(),
            |v, n| v.gt(n),
            |rate| {
                let zero = 0i32.into_pyobject(py)?.into_any();
                let errors = stats
                    .get_item(intern!(py, "errors"))?
                    .unwrap_or_else(|| zero.clone());
                let processed = stats.get_item(intern!(py, "processed"))?;
                let limit = match &processed {
                    Some(v) => v.mul(rate)?,
                    None => rate.into_pyobject(py)?.into_any(),
                };
                Ok(errors
                    .gt(limit)?
                    .then(|| (errors, processed.unwrap_or(zero))))
            },
        )
    }

    #[pyfunction]
    fn feedback_health_reasons(
        feedback: &Bound<'_, PyDict>,
        running: bool,
        age: Option<f64>,
    ) -> PyResult<Vec<String>> {
        super::feedback_health_reasons(feedback.as_any(), running, age, |count, limit| {
            feedback.py().get_type::<PyInt>().call1((count,))?.gt(limit)
        })
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add(
            "OBSERVED_CONTEXT_KEYS",
            PyTuple::new(m.py(), super::OBSERVED_CONTEXT_KEYS)?,
        )?;
        m.add_function(wrap_pyfunction!(super::transition_reason, m)?)?;
        m.add_function(wrap_pyfunction!(employee_event_recipient, m)?)?;
        m.add_function(wrap_pyfunction!(event_model_budget_remaining, m)?)?;
        m.add_function(wrap_pyfunction!(trigger_limits, m)?)?;
        m.add_function(wrap_pyfunction!(resolve_application_domain, m)?)?;
        m.add_function(wrap_pyfunction!(bus_health, m)?)?;
        m.add_function(wrap_pyfunction!(feedback_health_reasons, m)?)?;
        m.add_function(wrap_pyfunction!(validate_event_payload, m)?)
    }
}

#[test]
fn presence_and_probe_order() {
    let fields = [Ok::<_, ()>(true), Ok(false), Err(())];
    assert_eq!(missing_field(fields, false), Ok(Some(Missing::Field(1))));
    assert_eq!(missing_field(fields, true), Ok(None));
    assert_eq!(
        bus_health(false, 8001, 1, 1, None).unwrap().1,
        "NeuroBus 未运行"
    );
    assert_eq!(bus_health(true, 5000, 1, 10, None), None);
    assert_eq!(
        bus_health(true, 8001, 1, 1, Some((51, 70))).unwrap().0,
        "unhealthy"
    );
}
