//! Codex tools/parallel.rs separates admission from interruption. Here the
//! original worker and I/O evidence also fence retries of business mutations.
use crate::{
    execution::{tool_return, tool_settlement},
    runtime_receipts::unknown_output,
    step::receipt_retention,
    verification::{flag, text, Row},
};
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

type Value<'py> = Bound<'py, PyAny>;
type Witnesses<'py> = (Value<'py>, Value<'py>, Value<'py>, Value<'py>);

#[pyfunction]
fn executor_unknown(result: &Row<'_>, steps: &Value<'_>) -> PyResult<bool> {
    if unknown_output(result.as_any(), steps)? {
        return Ok(true);
    }
    let code = dict_field!(result, "error_code");
    Ok(code.is_truthy()?
        && code
            .str()?
            .call_method0(intern!(code.py(), "lower"))?
            .contains("unknown")?)
}

/// Reuse the admission scan's wait and reconciliation facts. Live proof is
/// consulted only for an eligible refusal and never overrides uncertain I/O.
#[pyfunction]
fn executor_settlement<'py>(
    step: &Value<'py>,
    action: &str,
    output: &Row<'py>,
    read_only: bool,
    steps: &Value<'py>,
    unresolved: &Row<'py>,
    witnesses: Witnesses<'py>,
) -> PyResult<Row<'py>> {
    let (envelopes, interrupted, attest, context) = witnesses;
    let unknown = executor_unknown(output, steps)?;
    let facts = if unknown {
        None
    } else {
        let (pending, wait, reconcile, lost) = receipt_retention(output, true, &envelopes)?;
        (!pending).then_some((wait, "", lost, reconcile))
    };
    let py = step.py();
    let tool = step.getattr(intern!(py, "tool_id"))?;
    let target = |name: &str, op: &str| -> PyResult<bool> {
        Ok(tool.eq(name)? && step.getattr(intern!(py, "action"))?.eq(op)?)
    };
    let uncertain = || interrupted.call0()?.is_truthy();
    let stale = !unknown
        && target("desktop_automation", "computer_execute")?
        && text(output, "error_code", "stale_observation")?
        && !uncertain()?;
    let employee = matches!(action, "execute" | "context")
        && tool.eq("employee")?
        && !flag(output, "success", true)?;
    let proof = if stale || employee {
        attest
            .call1((step, output, context))?
            .extract::<Option<Row<'py>>>()?
    } else {
        None
    };
    let receipt = proof.as_ref().unwrap_or(output);
    let success = flag(receipt, "success", true)?;
    let admitted = proof.is_some() || (success && target("enterprise_cognition", "plan")?);
    let decision = tool_settlement(uncertain()? || unknown, admitted, read_only, success, facts);
    if decision == "preserve" {
        return Ok(receipt.clone());
    }
    let result = receipt.copy()?;
    result.update(unresolved.as_mapping())?;
    Ok(result)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(executor_unknown, m)?)?;
    m.add_function(wrap_pyfunction!(executor_settlement, m)?)?;
    m.add_function(wrap_pyfunction!(worker_disposition, m)?)?;
    m.add_function(wrap_pyfunction!(executor_receipt, m)?)
}
