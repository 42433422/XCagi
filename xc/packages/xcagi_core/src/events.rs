//! Like Codex protocol::EventMsg, validate the declared event variant, not the
//! routing tag supplied by the caller. Payload values and identity stay in place.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyString, PyTuple};

#[pyfunction]
fn validate_event_payload(
    event: &Bound<'_, PyString>,
    payload: &Bound<'_, PyAny>,
    fields: &Bound<'_, PyTuple>,
    any_of: bool,
) -> PyResult<()> {
    // Membership, not truthiness: null and zero remain valid business values.
    for field in fields.iter_borrowed() {
        if payload.contains(field)? {
            if any_of {
                return Ok(());
            }
        } else if !any_of {
            let field = field.extract::<String>()?;
            return Err(PyValueError::new_err(format!(
                "{event} 缺少必要字段: {field}"
            )));
        }
    }
    if any_of {
        let alternatives = fields.extract::<Vec<String>>()?.join(" 或 ");
        return Err(PyValueError::new_err(format!(
            "{event} 需要 {alternatives}"
        )));
    }
    Ok(())
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(validate_event_payload, m)?)
}
