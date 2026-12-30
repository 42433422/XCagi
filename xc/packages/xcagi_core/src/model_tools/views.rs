//! Like Codex McpToolOutput::response_payload, expose a model view without
//! changing the persisted tool result. XCAGI additionally requires the
//! original verification and contract evidence before thinning a receipt.
use super::{projection, tool_model_fields};
use crate::memory_graph::object;
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyDict, PyList, PyTuple},
};

type Row<'py> = Bound<'py, PyDict>;
type Value<'py> = Bound<'py, PyAny>;

fn without<'py>(row: &Row<'py>, keys: &[&str]) -> PyResult<Row<'py>> {
    let public = row.copy()?;
    for key in keys {
        if public.contains(*key)? {
            public.del_item(*key)?;
        }
    }
    Ok(public)
}

fn model_result<'py>(
    receipt: &Row<'py>,
    kind: &str,
    call: &Value<'py>,
    output: &Value<'py>,
) -> PyResult<Row<'py>> {
    let py = receipt.py();
    let view = tool_model_fields(receipt, kind)?;
    let verification = receipt.as_any().get_item(intern!(py, "verification"))?;
    view.set_item(
        intern!(py, "verification"),
        tool_model_fields(&verification, "verification")?,
    )?;
    let public = tool_model_fields(call, "call")?;
    public.set_item(intern!(py, "output"), output)?;
    view.set_item(intern!(py, "tool_calls"), PyList::new(py, [public])?)?;
    Ok(view)
}

#[pyfunction(signature=(receipt, kind, catalog=None))]
pub(super) fn tool_model_view<'py>(
    receipt: &Row<'py>,
    kind: &str,
    catalog: Option<&Value<'py>>,
) -> PyResult<Row<'py>> {
    let py = receipt.py();
    if !matches!(kind, "assignment" | "published" | "catalog") {
        return Err(PyValueError::new_err("unknown tool receipt projection"));
    }
    let Some(item) = projection(receipt.as_any(), kind)? else {
        return Ok(receipt.clone());
    };
    if kind == "catalog" {
        let summarize = catalog.ok_or_else(|| PyValueError::new_err("missing catalog summary"))?;
        let output = summarize.call1((&item,))?;
        return if output.is_truthy()? {
            model_result(receipt, kind, &item, &output)
        } else {
            Ok(receipt.clone())
        };
    }
    if kind == "published" {
        let view = without(receipt, &["call_receipts", "result_manifest"])?;
        let public = without(item.cast::<PyDict>()?, &["metadata"])?;
        view.set_item("tool_calls", PyList::new(py, [public])?)?;
        view.set_item(
            "receipt_detail",
            object!(py; tool: "task_evidence", call_id: dict_field!(receipt, "call_id")),
        )?;
        return Ok(view);
    }
    let manifest = dict_field!(receipt, "result_manifest");
    let manifest = manifest.cast::<PyDict>()?;
    let refs = PyList::empty(py);
    if let Some(sources) = manifest.get_item(intern!(py, "sources"))? {
        let iterable = |v: &Value<'py>| -> PyResult<bool> {
            Ok(v.is_instance_of::<PyList>()
                || v.is_instance_of::<PyTuple>()
                || v.is_instance(&py.import("collections.abc")?.getattr("Iterable")?)?)
        };
        if !iterable(&sources)? {
            return Ok(receipt.clone());
        }
        // Check every group first. A malformed later source must not consume
        // an earlier iterator or yield a partial list of artifact references.
        let mut groups = Vec::new();
        for source in sources.try_iter()? {
            if let Ok(row) = source?.cast::<PyDict>() {
                if let Some(items) = row.get_item(intern!(py, "artifacts"))? {
                    if !iterable(&items)? {
                        return Ok(receipt.clone());
                    }
                    groups.push(items);
                }
            }
        }
        for items in groups {
            for artifact in items.try_iter()? {
                let artifact = artifact?;
                if artifact.is_instance_of::<PyDict>() {
                    refs.append(artifact)?;
                }
            }
        }
    }
    let data = without(item.cast::<PyDict>()?, &["node_outputs"])?;
    let output = object!(py; success: true, data: data);
    let call = dict_field!(receipt, "tool_calls").get_item(0)?;
    let view = model_result(receipt, kind, &call, &output)?;
    view.set_item("original_artifact_refs", refs)?;
    view.set_item("model_view", "assignment_outputs_once")?;
    view.set_item("result_manifest_digest", dict_field!(manifest, "digest"))?;
    Ok(view)
}
