//! Codex tools/registry.rs separates the returned call from result acceptance.
//! Reusing a receipt only permits verification, never a second business effect.
use super::*;
use crate::{context::View, execution::step_disposition, runtime_receipts::unknown_output};

#[pyfunction]
fn step_receipt_reusable<'p>(call: &Bound<'p, PyAny>, steps: &Bound<'p, PyType>) -> PyResult<bool> {
    let output = call.getattr("output")?;
    if !output.yes("success")? && !receipt_retention(output.cast()?, false, steps)?.0 {
        return Ok(false);
    }
    let metadata = call.getattr("metadata")?.cast_into::<PyDict>()?;
    let metadata = metadata.as_any();
    Ok(metadata.marked("verification_contract")?
        && metadata.marked("verification_output_sha256")?)
}

#[pyfunction]
fn step_completion(
    output: &Bound<'_, PyAny>,
    steps: &Bound<'_, PyType>,
    pending: bool,
    code: &Bound<'_, PyAny>,
) -> PyResult<(&'static str, &'static str, &'static str)> {
    let unknown = unknown_output(output, steps.as_any())?;
    let success = output.yes("success")?;
    let question = success && output.yes("requires_user_decision")? && output.marked("question")?;
    Ok(step_disposition(
        unknown,
        success,
        pending,
        code.string().unwrap_or_default(),
        question,
    ))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(step_receipt_reusable, m)?)?;
    m.add_function(wrap_pyfunction!(step_completion, m)?)
}
