//! Codex agent/status.rs leaves interrupted turns unresolved. Only the
//! original XCAGI child receipt can prove its files and business outcome.
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PySet, PyString};
type Value<'py> = Bound<'py, PyAny>;
type Dict<'py> = Bound<'py, PyDict>;

fn field<'py>(row: &Dict<'py>, key: &str) -> PyResult<Value<'py>> {
    let value = row.get_item(key)?;
    Ok(value.unwrap_or_else(|| row.py().None().into_bound(row.py())))
}

#[pyfunction]
fn receipt_agreement<'py>(
    row: &Dict<'py>,
    receipt: &Dict<'py>,
    complete: bool,
) -> PyResult<Option<Value<'py>>> {
    let state = field(row, "state")?;
    let status = field(receipt, "status")?;
    if !state.is_truthy()? || !status.is_truthy()? {
        return Ok(None);
    }
    if complete {
        if !field(receipt, "success")?.is(PyBool::new(row.py(), true)) {
            return Ok(None);
        }
        for (child, key) in [("child_run_id", "run_id"), ("child_task_id", "task_id")] {
            let id = field(row, child)?;
            if !id.is_truthy()? || !field(receipt, key)?.eq(id)? {
                return Ok(None);
            }
        }
    }
    let state = state.str()?.call_method0("strip")?;
    let pending = matches!(
        state.extract::<&str>(),
        Ok("" | "claimed" | "unknown" | "interrupted" | "partial" | "timed_out")
    );
    Ok((!pending && state.eq(status.str()?.call_method0("strip")?)?).then_some(state))
}

fn valid_id(id: &str) -> bool {
    let valid = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-');
    (1..=160).contains(&id.len()) && id.bytes().all(valid)
}

#[pyfunction]
fn verified_files<'py>(
    run: &Value<'py>,
    checked: &Bound<'py, PySet>,
    artifacts: &Value<'py>,
    key: &str,
    draft: Option<&Value<'py>>,
) -> PyResult<Vec<(Dict<'py>, Dict<'py>)>> {
    let mut files = Vec::new();
    let run = run.extract::<&str>().unwrap_or_default();
    if !valid_id(run) || checked.is_empty() {
        return Ok(files);
    }
    for raw in artifacts.try_iter()? {
        let Ok(item) = raw?.cast_into::<PyDict>() else {
            continue;
        };
        let Ok(meta) = field(&item, "metadata")?.cast_into::<PyDict>() else {
            continue;
        };
        let kind = field(&item, "artifact_type")?;
        let id = field(&item, "artifact_id")?;
        let name = field(&item, "name")?;
        let sha = field(&meta, "sha256")?;
        if !matches!(kind.extract::<&str>(), Ok("file" | "office_document"))
            || !id.extract::<&str>().is_ok_and(valid_id)
            || !name.is_instance_of::<PyString>()
            || !name.call_method0("strip")?.is_truthy()?
            || !sha.extract::<&str>().is_ok_and(crate::digest_text)
        {
            continue;
        }
        let marker = field(&meta, key)?;
        let (hash, publication) = if let Some(check) = draft {
            let proof = check.call1((marker,))?;
            if proof.is_none() {
                continue;
            }
            proof.extract::<(Value<'_>, Dict<'_>)>()?
        } else if marker.is_none() {
            (marker, PyDict::new(item.py()))
        } else {
            continue;
        };
        let uri = format!("/api/agent/runs/{run}/artifacts/{}", id.extract::<&str>()?);
        if checked.contains((&id, &sha, hash))? && field(&item, "uri")?.eq(&uri)? {
            files.push((item, publication));
        }
    }
    Ok(files)
}
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(receipt_agreement, m)?)?;
    m.add_function(wrap_pyfunction!(verified_files, m)?)
}
