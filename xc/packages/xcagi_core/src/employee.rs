//! Employee configuration decisions. The host retains identity, index hashing and I/O.
#[cfg(feature = "python")]
use pyo3::prelude::*;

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

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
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
