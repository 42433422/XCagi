//! Validate the provider snapshot before use, as in Codex's ModelProviderInfo.
//! XCAGI additionally binds every paid probe to its original host and route.
use crate::verification::{child, flag, text, Row};
use pyo3::{
    prelude::*,
    types::{PyInt, PyString},
};

type Value<'py> = Bound<'py, PyAny>;

// Preserve Python set membership's rejection of unhashable fields.
fn member(value: Value<'_>, allowed: &[&str]) -> PyResult<bool> {
    value.hash()?;
    Ok(value.extract::<&str>().is_ok_and(|s| allowed.contains(&s)))
}

#[pyfunction]
fn market_route_contract<'py>(
    snapshot: &Row<'py>,
    version: &str,
) -> PyResult<Option<(Row<'py>, Row<'py>)>> {
    let Some(route) = child(snapshot, "runtime")? else {
        return Ok(None);
    };
    let schemas = ["xcmax.xiaox-route.v1", "xcmax.codex-route.v1"];
    let token = dict_field!(snapshot, "route_token");
    if !member(dict_field!(&route, "schema"), &schemas)?
        || !text(&route, "codex_version", version)?
        || !text(&route, "gateway_kind", "market")?
        || !text(&route, "failover_policy", "disabled")?
        || !route.contains("upstream_vendor")?
        || !route.contains("response_model")?
        || !route.contains("max_model_calls")?
        || !route.contains("max_request_bytes")?
        || !token.is_instance_of::<PyString>()
        || !token.is_truthy()?
        || !dict_field!(snapshot, "config_revision").is_truthy()?
        || !member(
            dict_field!(snapshot, "key_source"),
            &["platform", "user_override"],
        )?
    {
        return Ok(None);
    }
    let Some(limits) = child(snapshot, "model_capabilities")? else {
        return Ok(None);
    };
    let valid = dict_field!(&limits, "context_window").is_exact_instance_of::<PyInt>()
        && dict_field!(&limits, "max_output_tokens").is_exact_instance_of::<PyInt>();
    Ok(valid.then_some((route, limits)))
}

// A partial, interrupted or unidentified journal cannot prove a binding change.
// Resolve the local host only for an otherwise exact, same-route record.
fn changed(row: &Row<'_>, route: &Value<'_>, host: &Value<'_>) -> PyResult<bool> {
    let Some(prior) = child(row, "host_identity")? else {
        return Ok(false);
    };
    let revision = dict_field!(&prior, "git_sha");
    let identity = dict_field!(row, "route_identity");
    let valid_sha = revision
        .extract::<&str>()
        .is_ok_and(|s| s.len() == 40 && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')));
    if prior.len() != 3
        || !valid_sha
        || !identity.extract::<&str>().is_ok_and(crate::digest_text)
        || !member(dict_field!(row, "state"), &["passed", "failed"])?
        || route.is_none()
    {
        return Ok(false);
    }
    for key in ["system", "machine"] {
        let Some(value) = prior.get_item(key)? else {
            return Ok(false);
        };
        if !value.is_instance_of::<PyString>() || !value.call_method0("strip")?.is_truthy()? {
            return Ok(false);
        }
    }
    Ok(identity.ne(route.getattr("identity")?)? || prior.ne(host.call0()?)?)
}

fn refresh(row: &Row<'_>, route: &Value<'_>, upgrade: bool) -> PyResult<bool> {
    Ok(upgrade
        && !route.is_none()
        && text(row, "state", "passed")?
        && dict_field!(row, "route_identity").eq(route.getattr("identity")?)?)
}

#[pyfunction]
fn qualification_superseded(
    row: &Row<'_>,
    route: &Value<'_>,
    host: &Value<'_>,
    upgrade: bool,
) -> PyResult<bool> {
    Ok(changed(row, route, host)? || refresh(row, route, upgrade)?)
}

#[pyfunction]
fn qualification_probe(
    row: &Row<'_>,
    route: &Value<'_>,
    host: &Value<'_>,
    retry: bool,
    upgrade: bool,
    reconciled: bool,
) -> PyResult<(&'static str, bool)> {
    let pending = dict_field!(row, "pending_request_id");
    let released = flag(row, "receipt_timeout_released", true)?;
    // A retry request does not release an unknown original request.
    let terminal = "runtime_qualification_receipt_unavailable";
    if reconciled
        && !(pending.is_none() && text(row, "error_code", terminal)? && (retry || released))
    {
        return Ok(("blocked", false));
    }
    if changed(row, route, host)? {
        return Ok(("probe", false));
    }
    if pending.is_truthy()? {
        return Ok(("reconcile", false));
    }
    if !row.is_empty()
        && !retry
        && !released
        && !flag(row, "model_attempted", false)?
        && !refresh(row, route, upgrade)?
    {
        return Ok(("blocked", false));
    }
    let used = flag(row, "automatic_receipt_retry_used", true)? || (!retry && released);
    Ok(("probe", used))
}

#[pyfunction]
fn qualification_failure_state(row: &Row<'_>, code: &str) -> PyResult<(&'static str, bool)> {
    if flag(row, "model_attempted", false)? {
        return Ok(("required", false));
    }
    if dict_field!(row, "pending_request_id").is_truthy()? {
        return Ok(match code {
            "runtime_qualification_receipt_pending" => ("in_progress", false),
            _ => ("blocked", false),
        });
    }
    let interrupted = text(row, "state", "interrupted")?;
    Ok((if interrupted { "interrupted" } else { "failed" }, true))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(market_route_contract, m)?)?;
    m.add_function(wrap_pyfunction!(qualification_superseded, m)?)?;
    m.add_function(wrap_pyfunction!(qualification_probe, m)?)?;
    m.add_function(wrap_pyfunction!(qualification_failure_state, m)?)
}
