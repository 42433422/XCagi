//! Codex RetryOn::should_retry adapted to the original tool receipt. As in
//! tools/orchestrator.rs, a retry remains subject to fresh host authorization.
#[cfg(feature = "python")]
use pyo3::{prelude::*, types::PyInt};

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn read_retry_allowed(
    code: &str,
    transient: bool,
    not_started: bool,
    retryable: bool,
    read_only: bool,
    idempotent: bool,
    low_risk: bool,
) -> bool {
    retryable
        && read_only
        && idempotent
        && low_risk
        && match code {
            "tool_unavailable" => transient,
            "tool_rate_limited" | "tool_concurrency_limited" | "tool_admission_timeout" => {
                transient || not_started
            }
            _ => false,
        }
}

/// ToolSpec counts the initial call. Only an exact integer zero is unspecified.
/// Preserve Python's unbounded counters without truncating or accepting bool.
#[cfg(feature = "python")]
#[pyfunction]
fn repair_limit(
    requested: u8,
    attempts: &Bound<'_, PyAny>,
    total: &Bound<'_, PyAny>,
) -> PyResult<u8> {
    if !total.is_exact_instance_of::<PyInt>() || total.lt(0)? {
        return Ok(0);
    }
    if total.eq(0)? {
        return Ok(requested);
    }
    if attempts.ge(total)? {
        return Ok(0);
    }
    Ok(if total.gt(requested)? {
        requested
    } else {
        total.extract::<u8>()? - 1
    })
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(read_retry_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(repair_limit, m)?)
}
