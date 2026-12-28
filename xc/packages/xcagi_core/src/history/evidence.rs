//! Keep user memory and dataset evidence separate. As in Codex memories/read,
//! retain source order and preserve the first observation of each identity.
use crate::context::View;
use crate::outcomes::Receipt;

const NESTED: &str = "user_memory_rag userMemoryRag memory_reference memoryReference";
const HITS: &str = "user_memory_hits userMemoryHits memory_hits memoryHits hits";
const ERRORS: &str = "user_memory_error userMemoryError memory_error memoryError";
const SUMMARY: &str = "user_memory_rag_summary userMemoryRagSummary user_memory_summary userMemorySummary memory_summary summary prompt_memory";

pub fn memory_marker<V: View>(row: &V) -> Result<bool, V::Error> {
    for key in [NESTED, HITS, ERRORS, SUMMARY]
        .into_iter()
        .flat_map(str::split_ascii_whitespace)
    {
        if key.starts_with("user") && row.get(key)?.is_some() {
            return Ok(true);
        }
    }
    for key in ["summary", "memory_summary", "prompt_memory", "context"] {
        if row
            .field(key)?
            .string()
            .is_some_and(|s| s.contains("UserMemoryRAG"))
        {
            return Ok(true);
        }
    }
    Ok(false)
}

fn first<V: View>(row: &V, keys: &'static str) -> Result<V, V::Error> {
    for key in keys.split_ascii_whitespace() {
        let v = row.field(key)?;
        if v.truthy()? {
            return Ok(v);
        }
    }
    Ok(row.null())
}

pub fn sources<V: Receipt>(
    rows: impl IntoIterator<Item = V>,
    memory: bool,
) -> Result<Vec<V>, V::Error> {
    let mut selected = Vec::new();
    for row in rows {
        if memory {
            if memory_marker(&row)? {
                selected.push(row.clone());
            }
            for key in NESTED.split_ascii_whitespace() {
                if let Some(nested) = row.get(key)?.filter(View::is_object) {
                    selected.push(nested);
                }
            }
        } else if row.field("chunks")?.is_list()
            || row.field("citations")?.is_list()
            || row.yes("rag_enabled")?
            || row.yes("retrieval_attempted")?
            || row.marked("rag_error")?
            || row.marked("retrieval_error")?
        {
            selected.push(row);
        }
    }
    Ok(selected)
}

/// Retain borrowed host values until display sanitization. Empty lists take
/// precedence over later aliases and must not expose another set of hits.
pub struct Observation<V> {
    pub fields: Vec<(&'static str, V)>,
    pub raw: Vec<(&'static str, V)>,
    pub entries: Vec<V>,
    pub citations: Vec<V>,
    pub retrieval: Option<(&'static str, bool)>,
}

pub fn decode<V: Receipt>(
    row: &V,
    memory: bool,
    literal: impl Fn(&'static str) -> V,
) -> Result<Option<Observation<V>>, V::Error> {
    let pick = |keys, default| {
        let v = first(row, keys)?;
        Ok(if v.is_null() { literal(default) } else { v })
    };
    let records = |v: V| {
        v.list()
            .into_iter()
            .flatten()
            .filter(View::is_object)
            .collect::<Vec<_>>()
    };
    let mut fields = Vec::new();
    let (entries, citations, retrieval, keys) = if memory {
        let mut hits = Vec::new();
        for key in HITS.split_ascii_whitespace() {
            let value = row.field(key)?;
            if value.is_list() {
                hits = records(value);
                break;
            }
        }
        let summary = pick(SUMMARY, "")?;
        let error = pick(ERRORS, "")?;
        if hits.is_empty()
            && ((!memory_marker(row)?
                && !summary
                    .string()
                    .is_some_and(|s| s.contains("UserMemoryRAG")))
                || (!summary.truthy()? && !error.truthy()?))
        {
            return Ok(None);
        }
        fields.push(("query", first(row, "query user_message message")?));
        fields.push((
            "source",
            pick(
                "source memory_source memorySource index_id collection",
                "user_memory_rag",
            )?,
        ));
        fields.push((
            "memory_type",
            pick("memory_type memoryType", "user_memory")?,
        ));
        fields.push(("summary", summary));
        fields.push(("error", error));
        fields.push((
            "top_k",
            if row.marked("top_k")? {
                row.field("top_k")?
            } else {
                row.field("topK")?
            },
        ));
        (hits,Vec::new(),None,"query user_message source memory_source index_id collection top_k user_memory_error memory_error")
    } else {
        let chunks = row.field("chunks")?;
        let citations = row.field("citations")?;
        let attempted = !row.no("rag_enabled")?
            && (chunks.is_list() || citations.is_list() || row.yes("retrieval_attempted")?);
        let chunks = records(chunks);
        let citations = records(citations);
        let empty = chunks.is_empty() && citations.is_empty();
        let mut error = pick("rag_error retrieval_error error", "")?;
        if empty && !error.truthy()? && !attempted {
            return Ok(None);
        }
        if !error.truthy()? && row.no("success")? {
            error = pick("message", "retrieval failed")?;
        }
        let outcome = if error.truthy()? {
            "failed"
        } else if empty {
            "empty"
        } else {
            "success"
        };
        let enabled = row.get("rag_enabled")?.map_or(Ok(true), |v| v.truthy())?;
        fields.push(("query", first(row, "query user_message")?));
        fields.push((
            "source",
            pick("dataset_id source document_id knowledge_source", "")?,
        ));
        fields.push(("retriever", pick("retriever retriever_id", "rag")?));
        fields.push(("error", error));
        fields.push(("top_k", row.field("top_k")?));
        (chunks,citations,Some((outcome,enabled)),"query user_message dataset_id source document_id top_k rag_enabled rag_error success retrieval_attempted")
    };
    let mut raw = Vec::new();
    for key in keys.split_ascii_whitespace() {
        if let Some(v) = row.get(key)? {
            raw.push((key, v));
        }
    }
    Ok(Some(Observation {
        fields,
        raw,
        entries,
        citations,
        retrieval,
    }))
}

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{
        prelude::*,
        types::{IntoPyDict, PyDict, PyList},
    };
    type Obj<'py> = Bound<'py, PyAny>;
    #[pyfunction]
    fn has_user_memory_marker(item: &Obj<'_>) -> PyResult<bool> {
        memory_marker(item)
    }
    #[pyfunction]
    fn trace_sources(rows: Vec<Obj<'_>>, memory: bool) -> PyResult<Vec<Obj<'_>>> {
        sources(rows, memory)
    }

    #[pyfunction]
    fn trace_fields<'py>(item: &Obj<'py>, memory: bool) -> PyResult<Option<Bound<'py, PyDict>>> {
        let py = item.py();
        let Some(row) = decode(item, memory, |s| {
            pyo3::types::PyString::new(py, s).into_any()
        })?
        else {
            return Ok(None);
        };
        let fields = row.fields.into_py_dict(py)?;
        let meta = PyDict::new(py);
        meta.set_item("raw_trace", row.raw.into_py_dict(py)?)?;
        fields.set_item("metadata", &meta)?;
        if let Some((outcome, enabled)) = row.retrieval {
            fields.set_item("chunks", row.entries)?;
            fields.set_item("citations", row.citations)?;
            meta.set_item("rag_enabled", enabled)?;
            meta.set_item("outcome", outcome)?;
        } else {
            meta.set_item("hit_count", row.entries.len())?;
            fields.set_item("hits", row.entries)?;
        }
        Ok(Some(fields))
    }

    #[pyfunction]
    fn trace_additions<'py>(
        previous: &Bound<'py, PyList>,
        incoming: &Bound<'py, PyList>,
        signature: &Obj<'py>,
    ) -> PyResult<Bound<'py, PyList>> {
        let added = PyList::empty(previous.py());
        crate::history::merge(
            PyDict::new(previous.py()),
            previous.iter(),
            incoming.iter(),
            |v| signature.call1((v,)),
            Ok,
            |row| added.append(&*row),
        )?;
        Ok(added)
    }
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(has_user_memory_marker, m)?)?;
        m.add_function(wrap_pyfunction!(trace_sources, m)?)?;
        m.add_function(wrap_pyfunction!(trace_fields, m)?)?;
        m.add_function(wrap_pyfunction!(trace_additions, m)?)
    }
}
#[cfg(feature = "python")]
pub(super) use python::register;

#[test]
fn memory_keeps_the_first_hit_list_and_never_inherits_dataset_records() {
    let data = serde_json::json!({
        "userMemoryHits": [], "hits": [{"id":"later"}], "summary": "memory",
        "memory_type":"fact", "source":"journal", "user_memory_error":"offline",
        "chunks":[{"id":"private"}], "rag_enabled":false
    });
    let rows = sources([&data], true).unwrap();
    let evidence = decode(&rows[0], true, |_| unreachable!()).unwrap().unwrap();
    assert!(evidence.entries.is_empty() && evidence.retrieval.is_none());
    assert_eq!(
        evidence.raw,
        [
            ("source", &data["source"]),
            ("user_memory_error", &data["user_memory_error"])
        ]
    );
    assert!(sources([&data["chunks"][0]], true).unwrap().is_empty());
}
