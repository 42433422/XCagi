//! Codex agent/status.rs leaves interrupted turns unresolved. Only the
//! original XCAGI child receipt can prove its files and business outcome.
use pyo3::types::{PyBool, PyDict, PySet, PyString};
use pyo3::{intern, prelude::*};
type Value<'py> = Bound<'py, PyAny>;
type Dict<'py> = Bound<'py, PyDict>;

#[pyfunction]
fn receipt_agreement<'py>(
    row: &Dict<'py>,
    receipt: &Dict<'py>,
    complete: bool,
) -> PyResult<Option<Value<'py>>> {
    let py = row.py();
    let state = dict_field!(row, "state");
    let status = dict_field!(receipt, "status");
    if !state.is_truthy()? || !status.is_truthy()? {
        return Ok(None);
    }
    if complete {
        if !dict_field!(receipt, "success").is(PyBool::new(row.py(), true)) {
            return Ok(None);
        }
        for (id, actual) in [
            (
                dict_field!(row, "child_run_id"),
                dict_field!(receipt, "run_id"),
            ),
            (
                dict_field!(row, "child_task_id"),
                dict_field!(receipt, "task_id"),
            ),
        ] {
            if !id.is_truthy()? || !actual.eq(id)? {
                return Ok(None);
            }
        }
    }
    let state = state.str()?.call_method0(intern!(py, "strip"))?;
    let pending = matches!(
        state.extract::<&str>(),
        Ok("" | "claimed" | "unknown" | "interrupted" | "partial" | "timed_out")
    );
    Ok((!pending && state.eq(status.str()?.call_method0(intern!(py, "strip"))?)?).then_some(state))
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
    key: &Bound<'py, PyString>,
    draft: Option<&Value<'py>>,
) -> PyResult<Vec<(Dict<'py>, Dict<'py>)>> {
    let py = run.py();
    let mut files = Vec::new();
    let run = run.extract::<&str>().unwrap_or_default();
    if !valid_id(run) || checked.is_empty() {
        return Ok(files);
    }
    for raw in artifacts.try_iter()? {
        let Ok(item) = raw?.cast_into::<PyDict>() else {
            continue;
        };
        let Ok(meta) = dict_field!(&item, "metadata").cast_into::<PyDict>() else {
            continue;
        };
        let kind = dict_field!(&item, "artifact_type");
        let id = dict_field!(&item, "artifact_id");
        let name = dict_field!(&item, "name");
        let sha = dict_field!(&meta, "sha256");
        if !matches!(kind.extract::<&str>(), Ok("file" | "office_document"))
            || !id.extract::<&str>().is_ok_and(valid_id)
            || !name.is_instance_of::<PyString>()
            || !name.call_method0(intern!(py, "strip"))?.is_truthy()?
            || !sha.extract::<&str>().is_ok_and(crate::digest_text)
        {
            continue;
        }
        let marker = meta
            .get_item(key)?
            .unwrap_or_else(|| py.None().into_bound(py));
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
        if checked.contains((&id, &sha, hash))? && dict_field!(&item, "uri").eq(&uri)? {
            files.push((item, publication));
        }
    }
    Ok(files)
}
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(receipt_agreement, m)?)?;
    m.add_function(wrap_pyfunction!(verified_files, m)?)
}
