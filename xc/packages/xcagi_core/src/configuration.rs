//! Like Codex ModelProviderInfo::validate, check the frozen provider before use.
//! Only an exact historical binding can supersede a prior paid probe.
pub mod ledger;
use crate::{
    context::{Meter, View},
    outcomes::Receipt,
    plan::Record,
};

pub trait Journal: Meter + Receipt + Record {
    fn fields(&self) -> usize;
}
impl Journal for &serde_json::Value {
    fn fields(&self) -> usize {
        self.as_object().map_or(0, serde_json::Map::len)
    }
}

fn member<R: Receipt>(value: R, allowed: &[&str]) -> Result<bool, R::Error> {
    value.hash_check()?;
    Ok(value.string().is_some_and(|s| allowed.contains(&s)))
}

// Codex session/turn.rs separates usage limits from model failures. Old hosts
// can signal an outstanding hold or balance problem, never a current PASS.
pub fn unavailable<R: Receipt>(
    row: &R,
    route: &R,
    host: Option<impl FnOnce() -> Result<R, R::Error>>,
) -> Result<bool, R::Error> {
    if !row.field("route_identity")?.same(route)? {
        return Ok(false);
    }
    let current = host.is_some();
    if let Some(host) = host {
        if !row.field("host_identity")?.same(&host()?)? {
            return Ok(false);
        }
    }
    if row.marked("pending_request_id")? {
        return Ok(true);
    }
    if current && !row.field("state")?.equals("failed")? {
        return Ok(false);
    }
    let code = row.field("error_code")?;
    code.hash_check()?;
    Ok(match code.string() {
        Some("runtime_model_quota_exhausted" | "runtime_model_account_overdue") => true,
        Some(
            "runtime_model_request_conflict"
            | "runtime_model_rate_limited"
            | "runtime_model_gateway_unavailable"
            | "runtime_qualification_receipt_pending"
            | "runtime_qualification_receipt_unknown",
        ) => current,
        _ => false,
    })
}

pub fn market_route<R: Meter + Receipt>(
    snapshot: &R,
    version: &str,
) -> Result<Option<(R, R)>, R::Error> {
    let Some(route) = snapshot.get("runtime")?.filter(View::is_object) else {
        return Ok(None);
    };
    let schemas = ["xcmax.xiaox-route.v1", "xcmax.codex-route.v1"];
    let token = snapshot.field("route_token")?;
    if !member(route.field("schema")?, &schemas)?
        || route.field("codex_version")?.string() != Some(version)
        || route.field("gateway_kind")?.string() != Some("market")
        || route.field("failover_policy")?.string() != Some("disabled")
        || route.get("upstream_vendor")?.is_none()
        || route.get("response_model")?.is_none()
        || route.get("max_model_calls")?.is_none()
        || route.get("max_request_bytes")?.is_none()
        || !token.is_string()
        || !token.truthy()?
        || !snapshot.marked("config_revision")?
        || !member(
            snapshot.field("key_source")?,
            &["platform", "user_override"],
        )?
    {
        return Ok(None);
    }
    let Some(limits) = snapshot.get("model_capabilities")?.filter(View::is_object) else {
        return Ok(None);
    };
    let valid =
        limits.field("context_window")?.integer() && limits.field("max_output_tokens")?.integer();
    Ok(valid.then_some((route, limits)))
}

fn changed<R: Journal>(
    row: &R,
    route: &R,
    host: impl FnOnce() -> Result<R, R::Error>,
) -> Result<bool, R::Error> {
    let Some(prior) = row.get("host_identity")?.filter(View::is_object) else {
        return Ok(false);
    };
    let identity = row.field("route_identity")?;
    let valid_sha = prior
        .field("git_sha")?
        .string()
        .is_some_and(|s| s.len() == 40 && s.bytes().all(|b| matches!(b,b'0'..=b'9'|b'a'..=b'f')));
    if prior.fields() != 3
        || !valid_sha
        || !identity.string().is_some_and(crate::digest_text)
        || !member(row.field("state")?, &["passed", "failed"])?
        || route.is_null()
        || !prior.field("system")?.nonblank()?
        || !prior.field("machine")?.nonblank()?
    {
        return Ok(false);
    }
    let Some(current) = route.attribute("identity")? else {
        return Ok(false);
    };
    Ok(identity.different(&current)? || prior.different(&host()?)?)
}

fn refresh<R: Journal>(row: &R, route: &R, upgrade: bool) -> Result<bool, R::Error> {
    if !upgrade || route.is_null() || row.field("state")?.string() != Some("passed") {
        return Ok(false);
    }
    match route.attribute("identity")? {
        Some(current) => row.field("route_identity")?.same(&current),
        None => Ok(false),
    }
}

pub fn superseded<R: Journal>(
    row: &R,
    route: &R,
    host: impl FnOnce() -> Result<R, R::Error>,
    upgrade: bool,
) -> Result<bool, R::Error> {
    Ok(changed(row, route, host)? || refresh(row, route, upgrade)?)
}

pub type Decision = (&'static str, bool);

pub fn probe<R: Journal>(
    row: &R,
    route: &R,
    host: impl FnOnce() -> Result<R, R::Error>,
    retry: bool,
    upgrade: bool,
    reconciled: bool,
) -> Result<Decision, R::Error> {
    let pending = row.field("pending_request_id")?;
    let released = row.yes("receipt_timeout_released")?;
    // A retry request does not release an unknown original request.
    if reconciled
        && !(pending.is_null()
            && row.field("error_code")?.string()
                == Some("runtime_qualification_receipt_unavailable")
            && (retry || released))
    {
        return Ok(("blocked", false));
    }
    if changed(row, route, host)? {
        return Ok(("probe", false));
    }
    if pending.truthy()? {
        return Ok(("reconcile", false));
    }
    if row.fields() != 0
        && !retry
        && !released
        && !row.no("model_attempted")?
        && !refresh(row, route, upgrade)?
    {
        return Ok(("blocked", false));
    }
    Ok((
        "probe",
        row.yes("automatic_receipt_retry_used")? || (!retry && released),
    ))
}

pub fn failure_state<R: Receipt>(row: &R, code: &str) -> Result<Decision, R::Error> {
    if row.no("model_attempted")? {
        return Ok(("required", false));
    }
    if row.marked("pending_request_id")? {
        return Ok(match code {
            "runtime_qualification_receipt_pending" => ("in_progress", false),
            _ => ("blocked", false),
        });
    }
    let interrupted = row.field("state")?.string() == Some("interrupted");
    Ok((if interrupted { "interrupted" } else { "failed" }, true))
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::Decision;
    use crate::verification::Row;
    use pyo3::{prelude::*, types::PyDict};
    type Obj<'py> = Bound<'py, PyAny>;

    impl super::Journal for Obj<'_> {
        fn fields(&self) -> usize {
            self.cast::<PyDict>().map_or(0, |v| v.len())
        }
    }

    #[pyfunction]
    fn route_setup_unavailable<'py>(
        row: &Row<'py>,
        route: &Obj<'py>,
        host: Option<&Obj<'py>>,
    ) -> PyResult<bool> {
        super::unavailable(row.as_any(), route, host.map(|f| move || f.call0()))
    }
    #[pyfunction]
    fn market_route_contract<'py>(
        snapshot: &Row<'py>,
        version: &str,
    ) -> PyResult<Option<(Obj<'py>, Obj<'py>)>> {
        super::market_route(snapshot.as_any(), version)
    }
    #[pyfunction]
    fn qualification_superseded<'py>(
        row: &Row<'py>,
        route: &Obj<'py>,
        host: &Obj<'py>,
        upgrade: bool,
    ) -> PyResult<bool> {
        super::superseded(row.as_any(), route, || host.call0(), upgrade)
    }
    #[pyfunction]
    fn qualification_probe<'py>(
        row: &Row<'py>,
        route: &Obj<'py>,
        host: &Obj<'py>,
        retry: bool,
        upgrade: bool,
        reconciled: bool,
    ) -> PyResult<Decision> {
        super::probe(
            row.as_any(),
            route,
            || host.call0(),
            retry,
            upgrade,
            reconciled,
        )
    }
    #[pyfunction]
    fn qualification_failure_state(row: &Row<'_>, code: &str) -> PyResult<Decision> {
        super::failure_state(row.as_any(), code)
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        super::ledger::host::register(m)?;
        m.add_function(wrap_pyfunction!(route_setup_unavailable, m)?)?;
        m.add_function(wrap_pyfunction!(market_route_contract, m)?)?;
        m.add_function(wrap_pyfunction!(qualification_superseded, m)?)?;
        m.add_function(wrap_pyfunction!(qualification_probe, m)?)?;
        m.add_function(wrap_pyfunction!(qualification_failure_state, m)?)
    }
}

#[test]
fn paid_retry_waits_for_a_terminal_receipt() {
    use serde_json::json;
    let row = &json!({"pending_request_id":"original","model_attempted":true});
    let route = &json!({"identity":"other"});
    for retry in [true, false] {
        assert_eq!(
            probe(&row, &route, || panic!(), retry, true, false).unwrap(),
            ("reconcile", false)
        );
        assert_eq!(
            probe(&row, &route, || panic!(), retry, true, true).unwrap(),
            ("blocked", false)
        );
    }
}
