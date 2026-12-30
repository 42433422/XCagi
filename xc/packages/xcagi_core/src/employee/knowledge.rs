//! As in Codex output-truncation, split only at Unicode boundaries. Employee
//! evidence keeps the source and prefix of each chunk, in the authorized order.
use crate::{context::View, memory_graph::object, runtime_receipts::trim, verification::Row};
use pyo3::{
    exceptions::{PyTypeError, PyValueError},
    intern,
    prelude::*,
    types::{PyDict, PyInt, PyList, PyString},
};
use std::sync::LazyLock;
type Obj<'py> = Bound<'py, PyAny>;

fn prefix(text: &str, limit: usize) -> &str {
    text.char_indices()
        .nth(limit)
        .map_or(text, |(end, _)| &text[..end])
}

#[pyfunction]
fn employee_knowledge_settings<'py>(manifest: &Obj<'py>) -> PyResult<Row<'py>> {
    let py = manifest.py();
    let memory = manifest.field("employee_config_v2")?.field("memory")?;
    let mut datasets = indexmap::IndexSet::new();
    if let Some(raw) = memory.field("knowledge_datasets")?.list() {
        for value in raw {
            if let Ok(text) = value.cast::<PyString>() {
                let id = trim(text.to_str()?);
                if !id.is_empty() {
                    datasets.insert(id.to_owned());
                }
            }
        }
    }
    let path = memory.field("knowledge_pack_dir")?;
    let path = if path.is_truthy()? {
        path.str()?
    } else {
        intern!(py, "").clone()
    };
    let dir = trim(path.to_str()?);
    let count = memory.field("knowledge_top_k")?;
    let top_k = if count.is_truthy()? {
        match py.get_type::<PyInt>().call1((count,)) {
            Ok(n) if n.lt(1)? => 1,
            Ok(n) if n.gt(10)? => 10,
            Ok(n) => n.extract::<i32>()?,
            Err(e)
                if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) =>
            {
                4
            }
            Err(e) => return Err(e),
        }
    } else {
        4
    };
    Ok(
        object!(py; datasets:datasets.into_iter().collect::<Vec<_>>(), pack_dir:if dir.is_empty() {"knowledge"} else {dir}, top_k:top_k),
    )
}

// Stay in the host Unicode representation for prompt text. A CPython
// slice counts code points without re-encoding every retrieved paragraph.
fn render<'py>(py: Python<'py>, sections: Vec<(String, Obj<'py>)>) -> PyResult<Obj<'py>> {
    use pyo3::types::PySlice;
    let empty = intern!(py, "");
    if sections.is_empty() {
        return Ok(empty.clone().into_any());
    }
    let parts = PyList::empty(py);
    parts.append(intern!(py, "【知识库参考】\n\n以下片段来自本员工绑定的知识库（与题目相关的会计准则、财管公式、法规和答题规范）。请优先据此作答并核对计算；如片段与题干给定口径或现行准则不一致，以题干和现行准则为准。"))?;
    let mut remaining = 7000;
    for (i, (source, text)) in sections.into_iter().enumerate() {
        let header = format!("[{}] 来源：{source}\n", i + 1);
        let header_len = header.chars().count();
        let len = text.len()?;
        let size = header_len + len.min(1200);
        if size > remaining && remaining <= 200 {
            break;
        }
        parts.append(intern!(py, "\n\n"))?;
        if header_len >= remaining {
            parts.append(prefix(&header, remaining))?;
            break;
        }
        parts.append(header)?;
        let take = (remaining - header_len).min(1200);
        if len > take {
            parts.append(text.get_item(PySlice::new(py, 0, take as isize, 1))?)?;
        } else {
            parts.append(text)?;
        }
        if size >= remaining {
            break;
        }
        remaining -= size;
    }
    empty.call_method1(intern!(py, "join"), (parts,))
}

// Consume the host iterator lazily so the seventh chunk cannot trigger
// another dataset read. A failed lookup discards the whole partial result.
#[pyfunction]
fn employee_knowledge_datasets<'py>(results: &Obj<'py>) -> PyResult<Obj<'py>> {
    let mut sections = Vec::new();
    for entry in results.try_iter()? {
        let (dataset, result): (String, Obj<'_>) = entry?.extract()?;
        if !result
            .call_method1(intern!(result.py(), "get"), ("status",))?
            .eq("completed")?
        {
            continue;
        }
        let chunks = result.call_method1(intern!(result.py(), "get"), ("chunks",))?;
        if !chunks.is_truthy()? {
            continue;
        }
        for chunk in chunks.try_iter()? {
            let chunk = chunk?;
            let text = chunk.field("text")?;
            if !text.is_truthy()? {
                continue;
            }
            let text = text.str()?.call_method0(intern!(text.py(), "strip"))?;
            if !text.is_truthy()? {
                continue;
            }
            let source = chunk.field("metadata")?.field("source")?;
            let source = if source.is_truthy()? {
                source
            } else {
                chunk.field("source")?
            };
            let source = if source.is_truthy()? {
                source.str()?.to_str()?.to_owned()
            } else {
                dataset.clone()
            };
            sections.push((format!("知识库:{dataset}·{source}"), text));
            if sections.len() == 6 {
                return render(results.py(), sections);
            }
        }
    }
    render(results.py(), sections)
}

#[pyfunction]
fn employee_pack_sections<'py>(files: &Obj<'py>) -> PyResult<Vec<Row<'py>>> {
    static HEADING: LazyLock<regex::Regex> =
        LazyLock::new(|| regex::Regex::new(r"(?m)^#{1,3}[\s\x1c-\x1f]").unwrap());
    let mut sections = Vec::new();
    for file in files.try_iter()? {
        let (name, raw): (String, Bound<'_, PyString>) = file?.extract()?;
        let raw = raw.to_str()?;
        let source = format!("知识库包:{name}");
        let mut start = 0;
        for end in HEADING.find_iter(raw).map(|m| m.start()).chain([raw.len()]) {
            let text = trim(&raw[start..end]);
            start = end;
            if text.chars().nth(19).is_some() {
                sections.push(object!(files.py(); source:&source, text:prefix(text, 1200)));
            }
        }
    }
    Ok(sections)
}

#[pyfunction]
fn employee_knowledge_prompt<'py>(
    sections: &Bound<'py, PyList>,
    ranked: Vec<usize>,
) -> PyResult<Obj<'py>> {
    let mut selected = Vec::new();
    for i in ranked {
        let row = sections.get_item(i)?;
        selected.push((
            row.get_item("source")?.str()?.to_str()?.to_owned(),
            row.get_item("text")?.str()?.into_any(),
        ));
    }
    render(sections.py(), selected)
}

native_functions!(pub(super) register; employee_knowledge_settings, employee_knowledge_datasets, employee_pack_sections, employee_knowledge_prompt);
