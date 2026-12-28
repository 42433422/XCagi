//! Codex tools/parallel.rs separates admission from interruption. Here the
//! original worker and I/O evidence also fence retries of business mutations.
use crate::{execution::tool_return, runtime_receipts::unknown_output, verification::Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList},
};

/// Cleanup has precedence unless the worker exited early. Never turn a
/// resource failure into a known refusal once the start signal was released.
#[pyfunction]
fn worker_disposition(
    clean: bool,
    early_exit: bool,
    resource: bool,
    received: bool,
    armed: bool,
) -> &'static str {
    match () {
        _ if !clean && !early_exit => "tool_cleanup_failed",
        _ if resource => "resource",
        _ if received => "receipt",
        _ if !armed => "tool_worker_not_started",
        _ if early_exit => "tool_worker_exited",
        _ => "tool_worker_incomplete",
    }
}

/// None means the host may use its normalized receipt after live rechecks.
/// Preserve the original evidence, including objects that cannot be serialized.
#[pyfunction]
fn executor_receipt<'py>(
    result: &Bound<'py, PyAny>,
    io: &Bound<'py, PyList>,
    timely: bool,
    returned: bool,
    steps: &Bound<'py, PyAny>,
    unknown: &Row<'py>,
    messages: &Row<'py>,
) -> PyResult<Option<Row<'py>>> {
    let py = result.py();
    let receipt = result.cast::<PyDict>().ok();
    let code = receipt
        .map(|row| row.call_method1(intern!(py, "get"), ("error_code",)))
        .transpose()?;
    let token = code
        .as_ref()
        .map(|value| value.extract::<&str>().unwrap_or_default());
    let mut timeout = false;
    if timely {
        for item in io.iter() {
            if item
                .call_method1(intern!(py, "get"), ("kind",))?
                .eq("http_timeout")?
            {
                timeout = true;
                break;
            }
        }
    }
    let outcome = tool_return(timely, !returned || !io.is_empty(), timeout, token);
    if let (Some(row), "receipt" | "query_refusal") = (receipt, outcome) {
        // Only the refusal itself is effect-free. Keep nested execution evidence.
        let mut evidence = row.clone();
        if outcome == "query_refusal" {
            evidence = row.copy()?;
            evidence.set_item("outcome", py.None())?;
        }
        if !unknown_output(&evidence, steps)? {
            return Ok(None);
        }
        let out = row.copy()?;
        out.update(unknown.as_mapping())?;
        return Ok(Some(out));
    }
    let out = unknown.copy()?;
    out.set_item("error_code", outcome)?;
    out.set_item(
        "reconciliation_evidence",
        receipt.cloned().unwrap_or_else(|| PyDict::new(py)),
    )?;
    out.set_item("io_reconciliation", io)?;
    out.set_item("message", messages.as_any().get_item(outcome)?)?;
    Ok(Some(out))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(worker_disposition, m)?)?;
    m.add_function(wrap_pyfunction!(executor_receipt, m)?)
}
