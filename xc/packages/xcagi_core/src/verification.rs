//! Codex FunctionCallOutputPayload.success is transport metadata. XCAGI also
//! requires positive evidence for the exact scope, after host authentication.
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
};
use std::collections::HashSet;

pub(crate) type Row<'py> = Bound<'py, PyDict>;
pub(crate) fn flag(row: &Row<'_>, key: &str, value: bool) -> PyResult<bool> {
    Ok(row
        .get_item(key)?
        .is_some_and(|x| x.is(PyBool::new(row.py(), value))))
}
pub(crate) fn text(row: &Row<'_>, key: &str, value: &str) -> PyResult<bool> {
    Ok(row
        .get_item(key)?
        .is_some_and(|x| x.extract::<&str>().ok() == Some(value)))
}
fn digest(row: &Row<'_>, key: &str) -> PyResult<bool> {
    Ok(row
        .get_item(key)?
        .is_some_and(|v| v.extract::<&str>().is_ok_and(crate::digest_text)))
}
pub(crate) fn nonempty(row: &Row<'_>, keys: &[&str]) -> PyResult<bool> {
    for key in keys {
        if !row.get_item(key)?.is_some_and(|v| {
            v.cast::<PyString>()
                .is_ok_and(|s| !s.to_string_lossy().is_empty())
        }) {
            return Ok(false);
        }
    }
    Ok(true)
}

fn qualifies(check: &Row<'_>, read: bool, control: bool) -> PyResult<bool> {
    let Some(evidence) = child(check, "evidence")? else {
        return Ok(false);
    };
    if evidence.is_empty() || !text(check, "status", "passed")? {
        return Ok(false);
    }
    if control {
        return text(check, "source", "host_confirmation_event");
    }
    if read {
        let extra = evidence.contains("business_fact_verified")?;
        return Ok(check.len() == 4
            && text(check, "check_id", "output_schema")?
            && text(check, "source", "host_tool_contract")?
            && digest(&evidence, "schema_sha256")?
            && evidence.len() == 1 + usize::from(extra)
            && (!extra || flag(&evidence, "business_fact_verified", false)?));
    }
    let Some(source) = check.get_item(intern!(check.py(), "source"))? else {
        return Ok(false);
    };
    if !source.cast::<PyString>().is_ok_and(|s| {
        !s.to_string_lossy()
            .trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
            .is_empty()
    }) || source.eq("super_employee_outbox")?
    {
        return Ok(false);
    }
    for k in ["scope", "completion_scope"] {
        if let Some(v) = evidence.get_item(k)? {
            if !v.is_instance_of::<PyString>()
                || v.eq("external_tool_receipt")?
                || v.eq("task_admission")?
            {
                return Ok(false);
            }
        }
    }
    for k in ["business_effect_verified", "business_execution_verified"] {
        if evidence
            .get_item(k)?
            .is_some_and(|v| !v.is(PyBool::new(evidence.py(), true)))
        {
            return Ok(false);
        }
    }
    Ok(true)
}

fn checks(row: &Row<'_>, read: bool, control: bool) -> PyResult<bool> {
    let Some(items) = row
        .get_item(intern!(row.py(), "checks"))?
        .and_then(|v| v.cast_into::<PyList>().ok())
    else {
        return Ok(false);
    };
    if items.is_empty()
        || (read
            && !control
            && (items.len() != 1 || !text(row, "code", "read_only_output_contract_checked")?))
    {
        return Ok(false);
    }
    for item in items.iter() {
        let Ok(check) = item.cast::<PyDict>() else {
            return Ok(false);
        };
        if !qualifies(check, read, control)? {
            return Ok(false);
        }
    }
    Ok(true)
}

// Distinguish a valid host-control observation from a business step. Every
// summary must contain business evidence of its own. Reject cycles without
// recursing through an untrusted report on the native stack.
#[pyfunction]
pub(crate) fn verification_supports_business_completion(
    report: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let py = report.py();
    let mut first = Some((report.clone(), false));
    let mut pending = Vec::new();
    let mut settled = HashSet::new();
    let mut path = HashSet::new();
    while let Some((item, exit)) = first.take().or_else(|| pending.pop()) {
        let Ok(row) = item.cast::<PyDict>() else {
            return Ok(false);
        };
        if exit {
            path.remove(&row.as_ptr());
            settled.insert(row.as_ptr());
            continue;
        }
        if row
            .get_item(intern!(py, "accepted"))?
            .is_some_and(|v| !v.is(PyBool::new(py, true)))
        {
            return Ok(false);
        }
        let Some(status) = row.get_item(intern!(py, "status"))? else {
            return Ok(false);
        };
        let read = match status.extract::<&str>() {
            Ok("not_required") => true,
            Ok("verified") => false,
            _ => return Ok(false),
        };
        if let Some(steps) = row.get_item(intern!(py, "steps"))? {
            if settled.contains(&row.as_ptr()) {
                continue;
            }
            let Ok(steps) = steps.cast::<PyList>() else {
                return Ok(false);
            };
            if !path.insert(row.as_ptr()) {
                return Ok(false);
            }
            pending.push((item.clone(), true));
            let start = pending.len();
            for step in steps.iter() {
                let Ok(child) = step.cast::<PyDict>() else {
                    return Ok(false);
                };
                if text(child, "status", "not_required")?
                    && text(child, "code", "host_control_answer_confirmed")?
                    && flag(child, "accepted", true)?
                    && checks(child, true, true)?
                {
                    continue;
                }
                pending.push((step, false));
            }
            if pending.len() == start {
                return Ok(false);
            }
        } else if !checks(row, read, false)? {
            return Ok(false);
        }
    }
    Ok(true)
}

pub(crate) fn child<'py>(row: &Row<'py>, key: &str) -> PyResult<Option<Row<'py>>> {
    Ok(row
        .get_item(key)?
        .and_then(|v| v.cast_into::<PyDict>().ok()))
}

fn valid_time(start: &Row<'_>, end: &Row<'_>, exact: bool) -> PyResult<bool> {
    let (Some(a), Some(b)) = (start.get_item("frozen_at")?, end.get_item("observed_at")?) else {
        return Ok(false);
    };
    for x in [&a, &b] {
        if x.is_instance_of::<PyBool>()
            || (exact && !x.is_exact_instance_of::<PyFloat>() && !x.is_exact_instance_of::<PyInt>())
            || !(x.is_instance_of::<PyInt>()
                || x.extract::<f64>()
                    .is_ok_and(|n| x.is_instance_of::<PyFloat>() && n.is_finite()))
        {
            return Ok(false);
        }
    }
    Ok(a.gt(0)? && a.le(b)?)
}

pub(crate) fn verified_surface(
    report: &Row<'_>,
    check: &Row<'_>,
    evidence: &Row<'_>,
    source: &str,
) -> PyResult<bool> {
    Ok(text(report, "protocol", "xcagi.result-verification.v1")?
        && text(report, "status", "verified")?
        && flag(report, "accepted", true)?
        && text(report, "code", "result_verified")?
        && text(check, "check_id", source)?
        && text(check, "source", source)?
        && text(check, "status", "passed")?
        && flag(evidence, "business_effect_verified", false)?)
}

#[pyfunction]
fn surface_policy(
    report: &Row<'_>,
    contract: &Row<'_>,
    output: &Row<'_>,
    check: &Row<'_>,
    owned: bool,
    actions: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let Some(acceptance) = child(contract, "surface_acceptance")? else {
        return Ok(false);
    };
    let Some(assertion) = child(&acceptance, "assertion")? else {
        return Ok(false);
    };
    let Some(evidence) = child(check, "evidence")? else {
        return Ok(false);
    };
    let document = !owned && text(&acceptance, "scope", "recorded_document_origin")?;
    let source = if owned {
        "owned_screen"
    } else if document {
        "computer_effect"
    } else {
        "browser_session"
    };
    if !(verified_surface(report, check, &evidence, source)?
        && text(contract, "protocol", "xcagi.result-verification.v1")?
        && flag(contract, "read_only", false)?
        && flag(output, "success", true)?
        && flag(&acceptance, "business_effect_verified", false)?)
    {
        return Ok(false);
    }
    if document {
        let Some(observed) = output
            .get_item("verification")?
            .and_then(|v| v.cast_into::<PyDict>().ok())
        else {
            return Ok(false);
        };
        return Ok(text(contract, "tool_id", "desktop_automation")?
            && text(contract, "action", "computer_execute")?
            && text(&evidence, "verification_scope", "recorded_document_origin")?
            && nonempty(&acceptance, &["effect_request_id"])?
            && flag(output, "verified", true)?
            && flag(output, "executed", true)?
            && text(&observed, "status", "passed")?
            && text(&observed, "kind", "document_origin")?
            && text(&assertion, "kind", "document_origin")?
            && nonempty(&assertion, &["expected"])?
            && valid_time(&acceptance, &observed, true)?);
    }
    let Some(session) = output.get_item("session_id")? else {
        return Ok(false);
    };
    let Some(action) = contract.get_item("action")? else {
        return Ok(false);
    };
    if !(nonempty(output, &["session_id"])?
        && action.is_instance_of::<PyString>()
        && flag(&acceptance, "current_state_verified", true)?
        && flag(&evidence, "current_state_verified", true)?
        && valid_time(&acceptance, &evidence, false)?
        && evidence.contains("assertion_sha256")?
        && evidence.contains("contract_sha256")?
        && session.eq(evidence.get_item("session_id")?)?)
    {
        return Ok(false);
    }
    if owned {
        let Some(request) = evidence.get_item("request_id")? else {
            return Ok(false);
        };
        return Ok(evidence.len() == 9
            && text(contract, "tool_id", "aiopen")?
            && action.extract::<&str>().is_ok_and(crate::mcp::screen_write)
            && text(&acceptance, "scope", "live_dom_assertions")?
            && text(&evidence, "verification_scope", "visible_dom_assertions")?
            && session.eq(assertion.get_item("session_id")?)?
            && nonempty(&evidence, &["request_id"])?
            && !request.eq(output.get_item("request_id")?)?
            && digest(&evidence, "assertion_sha256")?
            && digest(&evidence, "observations_sha256")?
            && digest(&evidence, "contract_sha256")?);
    }
    let Some(tool) = contract.get_item("tool_id")? else {
        return Ok(false);
    };
    let Some(expected) = assertion.get_item("expected")? else {
        return Ok(false);
    };
    if !(evidence.len() == 8
        && tool
            .cast::<PyString>()
            .is_ok_and(|s| s.to_string_lossy().starts_with("mcp__"))
        && actions.contains(&action)?
        && text(&acceptance, "scope", "live_page_assertion")?
        && text(&evidence, "verification_scope", "visible_page_assertion")?
        && nonempty(&acceptance, &["request_id", "session_scope"])?
        && digest(&acceptance, "config_sha256")?
        && digest(&evidence, "snapshot_sha256")?
        && expected.is_instance_of::<PyString>()
        && expected.call_method0("strip")?.is_truthy()?)
    {
        return Ok(false);
    }
    if action.eq("browser_navigate")? {
        return text(&assertion, "kind", "url");
    }
    Ok(text(&assertion, "kind", "text")?
        && session.eq(assertion.get_item("session_id")?)?
        && nonempty(
            &assertion,
            &["observation_call_id", "before_run_id", "before_call_id"],
        )?
        && digest(&assertion, "before_snapshot_sha256")?)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(
        verification_supports_business_completion,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(surface_policy, m)?)
}
