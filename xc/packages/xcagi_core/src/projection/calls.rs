//! Codex context_manager/normalize indexes both sides by call ID. Here a
//! missing counterpart must stay missing: neither a charge nor a success
//! can be synthesized for a persisted request.
use crate::context::View;
use pyo3::{
    prelude::*,
    types::{PyDict, PyList},
};
use std::collections::HashSet;
type Obj<'p> = Bound<'p, PyAny>;

#[pyfunction]
fn trace_rows<'p>(payload: &Obj<'p>, max_depth: i64) -> PyResult<Vec<Obj<'p>>> {
    let mut seen = HashSet::from([payload.as_ptr()]);
    let mut rows = vec![payload.clone()];
    let mut start = 0;
    for _ in 0..max_depth {
        let end = rows.len();
        if start == end {
            break;
        }
        for i in start..end {
            for key in ["data", "payload", "result"] {
                if let Some(row) = rows[i].get(key)? {
                    if row.is_object() && seen.insert(row.as_ptr()) {
                        rows.push(row);
                    }
                }
            }
        }
        start = end;
    }
    Ok(rows)
}

#[pyfunction]
fn unplanned_trace(rows: &Bound<'_, PyList>, external: bool) -> PyResult<bool> {
    for row in rows.iter() {
        if row.field("action")?.equals("tool_call")? {
            return Ok(true);
        }
        for key in ["toolCall", "tool_call", "tool_call_payload"] {
            if row.field(key)?.is_object() {
                return Ok(true);
            }
        }
        let mut auto = row.field("autoAction")?;
        if !auto.truthy()? {
            auto = row.field("auto_action")?;
        }
        if auto.field("type")?.equals("tool_call")? {
            return Ok(true);
        }
        if !external {
            for key in ["legacy_tool_records", "_tool_records", "tool_records"] {
                let v = row.field(key)?;
                if v.is_list() && v.truthy()? {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

#[pyfunction]
fn project_model_receipts<'p>(
    requests: &Bound<'p, PyDict>,
    calls: &Bound<'p, PyDict>,
    emit: &Obj<'p>,
) -> PyResult<()> {
    // The original Python keys retain their equality, insertion order and
    // Unicode representation. Only positions cross between the two indexes.
    let py = requests.py();
    let positions = PyDict::new(py);
    let mut groups = vec![Vec::new(); requests.len()];
    for (i, (key, _)) in requests.iter().enumerate() {
        positions.set_item(key, i)?;
    }
    let mut calls_by_index = Vec::with_capacity(calls.len());
    for (i, (id, call)) in calls.iter().enumerate() {
        let meta = call.getattr(pyo3::intern!(py, "metadata"))?;
        let mut alias = meta.field("request_id")?;
        if !alias.truthy()? {
            alias = meta.field("raw_trace")?.field("request_id")?;
        }
        let alias = if alias.truthy()? {
            alias.str()?
        } else {
            pyo3::intern!(py, "").clone()
        };
        let mut matches = 0;
        for key in [&id, alias.as_any()] {
            if let Some(j) = positions.get_item(key)? {
                let group = &mut groups[j.extract::<usize>()?];
                if group.last() != Some(&i) {
                    group.push(i);
                    matches += 1;
                }
            }
        }
        calls_by_index.push((id, alias, call, matches, false, false));
    }
    for (key, request) in requests.iter() {
        if !request.is_object() {
            continue;
        }
        let id = key.str()?;
        let indexes = positions
            .get_item(&id)?
            .map(|v| v.extract::<usize>())
            .transpose()?;
        let group = indexes.map_or(&[][..], |j| groups[j].as_slice());
        if let [i] = group {
            let (_, _, call, n, matched, _) = &mut calls_by_index[*i];
            if *n == 1 {
                *matched = true;
                emit.call1((id, request, &*call, false))?;
                continue;
            }
        }
        let conflicts = PyList::empty(py);
        for &i in group {
            let (key, _, _, _, _, conflicted) = &mut calls_by_index[i];
            *conflicted = true;
            conflicts.append(&*key)?;
        }
        emit.call1((id, request, py.None(), conflicts))?;
    }
    for (_, alias, call, _, matched, conflicted) in calls_by_index {
        if !matched {
            emit.call1((alias, py.None(), call, conflicted))?;
        }
    }
    Ok(())
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(trace_rows, m)?)?;
    m.add_function(wrap_pyfunction!(unplanned_trace, m)?)?;
    m.add_function(wrap_pyfunction!(project_model_receipts, m)?)
}
