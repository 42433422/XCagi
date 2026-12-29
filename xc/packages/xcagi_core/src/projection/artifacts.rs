//! Collect attachment references before projection as in Codex
//! context_manager/media_availability.rs. XCAGI resolves explicit records
//! before inferred ones so history::merge preserves their attribution.
use crate::context::View;
use pyo3::{
    prelude::*,
    types::{PyDict, PyList, PySet},
};
type Obj<'a> = Bound<'a, PyAny>;
type Kind = &'static str;

#[pyfunction]
fn trace_artifact_sources(rows: Vec<Obj<'_>>, inferred: bool) -> PyResult<Vec<(Kind, Obj<'_>)>> {
    let mut found = vec![];
    let decoders = [
        ("ocr", "ocr_result ocr recognized_text", "text ocr_text"),
        (
            "file",
            "file_analysis analysis_result",
            "parser_used suggested_use db_meta extension",
        ),
        (
            "doc",
            "document generated_document office_document",
            "document download_url pickup_token document_url doc_url",
        ),
        ("excel", "excel_analysis", "preview_data"),
    ];
    for row in rows {
        if !inferred {
            let values = row.field("artifacts")?;
            if values.is_object() {
                found.push(("", values));
            } else if let Ok(list) = values.cast::<PyList>() {
                found.extend(list.iter().filter(View::is_object).map(|v| ("", v)));
            }
            if let Some(v) = row.get("artifact")?.filter(View::is_object) {
                found.push(("", v));
            }
            continue;
        }
        for (kind, nested, _) in decoders {
            for key in nested.split_ascii_whitespace() {
                if let Some(v) = row.get(key)?.filter(View::is_object) {
                    found.push((if kind == "doc" { "nested_doc" } else { kind }, v));
                }
            }
        }
        for (kind, _, markers) in decoders {
            for key in markers.split_ascii_whitespace() {
                if row.get(key)?.is_some() {
                    found.push((kind, row.clone()));
                    break;
                }
            }
        }
    }
    Ok(found)
}

#[pyfunction]
fn trace_file_kind(parser: &str, extension: &str, usage: &str) -> Kind {
    match extension {
        _ if parser == "sqlite_db" || extension == ".db" || usage.ends_with("_db") => {
            "database_file"
        }
        ".xlsx" | ".xls" | ".xlsm" => "excel_file",
        _ if parser.contains("excel") => "excel_file",
        ".pdf" => "pdf_document",
        _ if parser.contains("pdf") => "pdf_document",
        ".doc" | ".docx" | ".ppt" | ".pptx" => "office_document",
        _ if parser.contains("office") => "office_document",
        _ => "file_analysis",
    }
}

#[pyfunction]
fn trace_document_format(name: &str, mime: &str) -> (Kind, Kind) {
    let name = name.trim().to_ascii_lowercase();
    let mime = mime.trim().to_ascii_lowercase();
    let ext = name.rsplit_once('.').map(|(_, ext)| ext);
    let inferred = match ext {
        Some("pdf") => "application/pdf",
        Some("docx") => "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        Some("xlsx") => "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        Some("pptx") => "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        _ => "",
    };
    let kind = if ext == Some("pdf") || mime == "application/pdf" {
        "pdf_document"
    } else if !inferred.is_empty()
        || matches!(ext, Some("doc" | "xls" | "ppt"))
        || mime.contains("officedocument")
    {
        "office_document"
    } else {
        "document_file"
    };
    (kind, inferred)
}

#[pyfunction]
fn trace_artifact_metadata(run: &Obj<'_>, publish: bool) -> PyResult<()> {
    let py = run.py();
    let artifacts = run.getattr("artifacts")?;
    let count = artifacts.len()?;
    if publish && count == 0 {
        return Ok(());
    }
    let meta = run.getattr("metadata")?;
    if !publish {
        let types = PySet::empty(py)?;
        for row in artifacts.try_iter()? {
            types.add(row?.getattr("artifact_type")?)?;
        }
        let kinds = PyList::new(py, types.iter())?;
        kinds.sort()?;
        meta.set_item("artifact_count", count)?;
        meta.set_item("artifact_types", kinds)?;
    } else {
        let output = run.getattr("final_output")?;
        let final_output = if output.is_truthy()? {
            py.get_type::<PyDict>().call1((output,))?
        } else {
            PyDict::new(py).into_any()
        };
        let items = PyList::empty(py);
        for row in artifacts.try_iter()? {
            items.append(row?.call_method0("to_dict")?)?;
        }
        final_output.set_item("artifacts", items)?;
        final_output.set_item("artifact_count", count)?;
        let ingests = meta.field("dataset_ingests")?;
        if ingests.is_truthy()? {
            final_output.set_item("dataset_ingests", ingests)?;
            final_output.set_item(
                "dataset_ingest_count",
                meta.call_method1("get", ("dataset_ingest_count", 0))?,
            )?;
        }
        run.setattr("final_output", final_output)?;
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(trace_artifact_sources, m)?)?;
    m.add_function(wrap_pyfunction!(trace_document_format, m)?)?;
    m.add_function(wrap_pyfunction!(trace_file_kind, m)?)?;
    m.add_function(wrap_pyfunction!(trace_artifact_metadata, m)?)
}
