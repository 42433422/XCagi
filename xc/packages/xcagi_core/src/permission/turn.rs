//! Tool text contributes observations only. A worker generation can replace
//! a claim only within the same run and operation kind.
use super::{tool_context_fields, Fields};
use crate::{memory_graph::object, verification::flag};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyFrozenSet, PyInt, PyList, PySlice, PyString},
};

#[pyfunction(signature = (result, *, action))]
fn reject_empty_business_result<'py>(
    result: &Fields<'py>,
    action: &str,
) -> PyResult<Option<Fields<'py>>> {
    if !flag(result, "success", true)? {
        return Ok(None);
    }
    let py = result.py();
    let data = match result.get_item(intern!(py, "data"))? {
        Some(value) => value,
        None => match result.get_item(intern!(py, "result"))? {
            Some(value) => value,
            None => return Ok(None),
        },
    };
    if data
        .cast_exact::<PyList>()
        .is_ok_and(|list| !list.is_empty())
    {
        return Ok(None);
    }
    if data.is_none()
        || data.eq(intern!(py, ""))?
        || (!matches!(
            action,
            "read" | "query" | "list" | "ledger_query" | "exists"
        ) && data.eq(PyList::empty(py))?)
    {
        let out = result.copy()?;
        out.set_item("success", false)?;
        out.set_item("error_code", "empty_business_result")?;
        out.set_item("retryable", false)?;
        out.set_item("message", "空结果不能当作业务成功")?;
        return Ok(Some(out));
    }
    Ok(None)
}

#[pyfunction]
fn expired_lease_claim(
    owner: &Bound<'_, PyString>,
    marker: &str,
    generation: &Bound<'_, PyInt>,
    liveness: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let py = owner.py();
    let raw = owner.to_string_lossy();
    let mut parts = raw.splitn(7, ':');
    if let [Some(_), Some(kind), Some(run), Some(previous), Some(_), Some(_), None] =
        std::array::from_fn(|_| parts.next())
    {
        if kind.ends_with("-lease-v1") {
            let mut expected = marker.split(':');
            let prior = PyString::new(py, previous);
            return Ok(expected.next() == Some(kind)
                && expected.next() == Some(run)
                && prior.call_method0(intern!(py, "isdigit"))?.is_truthy()?
                && py.get_type::<PyInt>().call1((prior,))?.lt(generation)?);
        }
    }
    // Legacy reads have no generation. Unknown owner liveness must fail closed.
    Ok(marker.starts_with("read-lease-v1:") && liveness.call1((owner,))?.eq("dead")?)
}

#[pyfunction]
fn tool_turn_context<'py>(
    merged: Fields<'py>,
    updates: &Fields<'py>,
    blocked: &Bound<'py, PyFrozenSet>,
) -> PyResult<Fields<'py>> {
    let py = merged.py();
    let sources = PyList::empty(py);
    let prior = dict_field!(&merged, "untrusted_sources");
    if prior.is_truthy()? {
        for item in prior.try_iter()? {
            let row = item?;
            if row.is_instance_of::<PyDict>() {
                sources.append(row)?
            }
        }
    }
    let text_limit = PySlice::new(py, 0, 4000, 1);
    let fallback = |value: Bound<'py, PyAny>, default: &'static str| {
        if value.is_truthy()? {
            value.str()
        } else {
            Ok(PyString::new(py, default))
        }
    };
    for (key, value) in tool_context_fields(updates, blocked, None)?.iter() {
        match key.extract::<&str>() {
            Ok("untrusted_sources") if value.is_instance_of::<PyList>() => {
                let limit = PySlice::new(py, 0, 40, 1);
                for item in value.try_iter()? {
                    let item = item?;
                    if let Ok(row) = item.cast::<PyDict>() {
                        let source =
                            fallback(dict_field!(row, "source"), "unknown")?.get_item(&limit)?;
                        let text = fallback(dict_field!(row, "text"), "")?.get_item(&text_limit)?;
                        sources.append(object!(py;source:source,text:text))?;
                    }
                }
            }
            Ok("message" | "document" | "knowledge" | "email" | "excel" | "ticket") => {
                sources.append(object!(py;source:key,text:value.str()?.get_item(&text_limit)?))?;
            }
            _ => merged.set_item(key, value)?,
        }
    }
    let system = fallback(dict_field!(&merged, "system_instruction"), "")?;
    merged.set_item("untrusted_sources", &sources)?;
    merged.set_item("context_summary", object!(py;system:system,data:sources))?;
    Ok(merged)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(reject_empty_business_result, m)?)?;
    m.add_function(wrap_pyfunction!(expired_lease_claim, m)?)?;
    m.add_function(wrap_pyfunction!(tool_turn_context, m)?)
}
