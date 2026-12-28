// Adapted from codex-api/src/sse/responses.rs. Only display text and
// reasoning summaries belong in the durable desktop/mobile progress feed.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn delta_channel(kind: &str) -> Option<&'static str> {
    match kind {
        "response.output_text.delta" => Some("reply"),
        "response.reasoning_summary_text.delta" => Some("reasoning"),
        _ => None,
    }
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    use pyo3::prelude::*;
    m.add_function(wrap_pyfunction!(delta_channel, m)?)
}
