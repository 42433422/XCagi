//! Employee configuration decisions. The host retains identity, index hashing and I/O.
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyString},
};

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_flag(value: &str) -> bool {
    matches!(value, "1" | "true" | "yes" | "on")
}

/// Return short-term enabled, long-term enabled and user-scoped.
#[cfg_attr(feature = "python", pyfunction)]
pub fn memory_options(kind: &str, scope: &str, long_term: bool) -> (bool, bool, bool) {
    let active = !matches!(kind, "none" | "stateless" | "off" | "");
    let shared = matches!(scope, "tenant" | "enterprise" | "tenant_shared");
    (active, active && long_term, !active || !shared)
}

/// An explicit primary already enabled in the manifest retains its original position.
#[cfg_attr(feature = "python", pyfunction)]
pub fn perception_options(primary: &str, enabled: [bool; 3]) -> (&'static str, Vec<&'static str>) {
    let kinds = ["document", "image", "audio", "text"];
    let mut modes: Vec<_> = kinds
        .into_iter()
        .zip(enabled)
        .filter_map(|(s, on)| on.then_some(s))
        .collect();
    let explicit = kinds.into_iter().find(|&s| s == primary);
    if let Some(s) = explicit.filter(|s| !modes.contains(s)) {
        modes.insert(0, s);
    }
    if !modes.contains(&"text") {
        modes.push("text");
    }
    (explicit.unwrap_or(modes[0]), modes)
}

const MEMORY_PREFIX: &str = "emp:v2:";

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_memory_owner(owner: &str) -> bool {
    owner
        .strip_prefix(MEMORY_PREFIX)
        .is_some_and(crate::digest_text)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_run_source(metadata: &Bound<'_, PyDict>) -> PyResult<bool> {
    for key in ["run_id", "agent_run_id", "employee_run_id"] {
        let Some(value) = metadata.get_item(key)? else {
            continue;
        };
        if value.is_instance_of::<PyString>()
            || value.is_instance_of::<PyInt>() && !value.is_instance_of::<PyBool>()
        {
            let text = value.str()?.call_method0(intern!(metadata.py(), "strip"))?;
            if text.is_truthy()? && !text.eq("0")? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

/// Codex memory citations retain the originating thread. Employee observations
/// additionally require a tenant and worker match, even when shared.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_memory_matches(
    meta: &Bound<'_, PyDict>,
    employee: &Bound<'_, PyString>,
    tenant: &Bound<'_, PyString>,
    viewer: &Bound<'_, PyString>,
    private: bool,
    long_term: bool,
) -> PyResult<bool> {
    let identity = |key: &str, expected: &Bound<'_, PyString>| -> PyResult<bool> {
        let Some(value) = meta.get_item(key)? else {
            return Ok(false);
        };
        Ok(value.is_truthy()? && value.str()?.as_any().eq(expected)?)
    };
    let matches = |key: &str, expected: &str| match meta.get_item(key)? {
        Some(actual) => actual.eq(expected),
        None => Ok(false),
    };
    let Some(status) = meta.get_item("execution_status")? else {
        return Ok(false);
    };
    let expected = if private { "user" } else { "tenant" };
    if !status.is_instance_of::<PyString>()
        || !(status.eq("completed")? || status.eq("failed")?)
        || !identity("employee_id", employee)?
        || !identity("tenant_id", tenant)?
        || !matches("memory_scope", expected)?
    {
        return Ok(false);
    }
    if long_term && (!matches("provenance_status", "linked_run")? || !employee_run_source(meta)?) {
        return Ok(false);
    }
    Ok((long_term && !private) || identity("user_id", viewer)?)
}

pub(crate) const ID_KEYS: [&str; 4] = ["employee_id", "pack_id", "tool_name", "id"];

#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn requested_employee<'py>(params: &Bound<'py, PyDict>) -> PyResult<Bound<'py, PyAny>> {
    for key in ID_KEYS {
        if let Some(v) = params.get_item(key)? {
            if v.is_truthy()? {
                return v.str()?.call_method0(intern!(params.py(), "strip"));
            }
        }
    }
    Ok(PyString::new(params.py(), "").into_any())
}

// A nested argument wins over the same top-level argument. Dispatch removes
// its additional host-only controls after the shared projection.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_payload<'py>(params: &Bound<'py, PyDict>) -> PyResult<Bound<'py, PyDict>> {
    let payload = match crate::verification::child(params, "input")? {
        Some(input) => input.copy()?,
        None => PyDict::new(params.py()),
    };
    for (key, val) in params.iter() {
        if key
            .extract::<&str>()
            .is_ok_and(|k| ID_KEYS.contains(&k) || matches!(k, "task" | "user_request" | "input"))
        {
            continue;
        }
        if !payload.contains(&key)? {
            payload.set_item(key, val)?;
        }
    }
    Ok(payload)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(requested_employee, m)?)?;
    m.add_function(wrap_pyfunction!(employee_payload, m)?)?;
    m.add("EMPLOYEE_MEMORY_PREFIX", MEMORY_PREFIX)?;
    m.add_function(wrap_pyfunction!(employee_memory_owner, m)?)?;
    m.add_function(wrap_pyfunction!(employee_run_source, m)?)?;
    m.add_function(wrap_pyfunction!(employee_memory_matches, m)?)?;
    m.add_function(wrap_pyfunction!(employee_flag, m)?)?;
    m.add_function(wrap_pyfunction!(memory_options, m)?)?;
    m.add_function(wrap_pyfunction!(perception_options, m)?)
}

#[test]
fn memory_is_private_by_default_and_modality_order_is_stable() {
    assert_eq!(memory_options("off", "tenant", true), (false, false, true));
    assert_eq!(
        memory_options("session", "shared", true),
        (true, true, true)
    );
    assert_eq!(
        perception_options("image", [true, true, false]),
        ("image", vec!["document", "image", "text"])
    );
}
