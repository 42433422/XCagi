//! Reconcile by committed identity before considering local order, as in
//! Codex history/reconciled_retained_context. XCAGI has separate evidence
//! families and the locked SQL run is the only source of committed ordinals.
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyDict, PyList, PySet, PyString, PyTuple},
};

type Item<'py> = Bound<'py, PyAny>;

/// Read-only queries exclude all existing identities. A protected family
/// additionally rejects any rewrite of its original rows, including retagging.
#[pyfunction(signature=(previous, run, kind, *, changed=None, missing=None, prefix=false, lifecycle=None, layout=None, retain=false))]
#[expect(
    clippy::too_many_arguments,
    reason = "Preserve named Python options for history and lifecycle callers"
)]
fn event_delta<'py>(
    previous: Option<&Item<'py>>,
    run: &Item<'py>,
    kind: &Bound<'py, PyString>,
    changed: Option<&str>,
    missing: Option<&str>,
    prefix: bool,
    lifecycle: Option<&Bound<'py, PyTuple>>,
    layout: Option<&crate::record::RecordLayout>,
    retain: bool,
) -> PyResult<Option<Bound<'py, PyList>>> {
    let py = run.py();
    let events = intern!(py, "events");
    let id = intern!(py, "event_id");
    let prefix_text = prefix.then(|| kind.to_cow()).transpose()?;
    let matches = |e: &Item<'py>| -> PyResult<bool> {
        if let Some(types) = lifecycle {
            let data = e.getattr(intern!(py, "data"))?;
            return Ok(dict_field!(data.cast::<PyDict>()?, "protocol").eq(kind)?
                || types.contains(e.getattr(intern!(py, "event_type"))?)?);
        }
        let tag = e.getattr(intern!(py, "event_type"))?;
        if let Some(start) = &prefix_text {
            if let Ok(text) = tag.extract::<&str>() {
                return Ok(text.starts_with(start.as_ref()));
            }
            return tag
                .call_method1(intern!(py, "startswith"), (kind,))?
                .is_truthy();
        }
        tag.eq(kind)
    };
    let protected = changed.is_some() || missing.is_some() || lifecycle.is_some();
    let originals = PyDict::new(py);
    if let Some(old) = previous {
        for e in old.getattr(events)?.cast::<PyList>()?.iter() {
            if !protected || matches(&e)? {
                originals.set_item(e.getattr(id)?, e)?;
            }
        }
    }
    let additions = PyList::empty(py);
    let retained = PySet::empty(py)?;
    for e in run.getattr(events)?.cast::<PyList>()?.iter() {
        // A stale save retains committed lifecycle identities only. Other
        // history is merged separately from the locked SQL snapshot.
        if retain {
            if !matches(&e)? || originals.contains(e.getattr(id)?)? {
                additions.append(e)?;
            }
            continue;
        }
        if originals.is_empty() || !protected {
            if matches(&e)? && !originals.contains(e.getattr(id)?)? {
                additions.append(e)?;
            }
            continue;
        }
        let key = e.getattr(id)?;
        if let Some(old) = originals.get_item(&key)? {
            if (lifecycle.is_none() || matches(&e)?) && (lifecycle.is_some() || changed.is_some()) {
                let same = if let Some(layout) = layout {
                    layout.same_event(&e, &old)?
                } else {
                    let dump = intern!(py, "to_dict");
                    e.call_method0(dump)?.eq(old.call_method0(dump)?)?
                };
                if !same {
                    if let Some(reason) = changed {
                        return Err(PyValueError::new_err(reason.to_owned()));
                    }
                    return Ok(None);
                }
            }
            if missing.is_some() {
                retained.add(key)?;
            }
        } else if matches(&e)? {
            additions.append(e)?;
        }
    }
    if let Some(reason) = missing {
        if retained.len() != originals.len() {
            return Err(PyValueError::new_err(reason.to_owned()));
        }
    }
    Ok(Some(additions))
}

/// Discard provisional ordinals on newly seen rows only. A failed write
/// may already have numbered a different suffix in the caller's snapshot.
#[pyfunction]
fn merge_run_events<'py>(
    previous: &Bound<'py, PyList>,
    incoming: &Bound<'py, PyList>,
    deepcopy: &Item<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let py = incoming.py();
    let rows = PyDict::new(py);
    let id = intern!(py, "event_id");
    for event in previous.iter() {
        rows.set_item(event.getattr(id)?, deepcopy.call1((event,))?)?;
    }
    for event in incoming.iter() {
        let key = event.getattr(id)?;
        if !rows.contains(&key)? {
            event.setattr(intern!(py, "sequence"), 0)?;
            rows.set_item(key, event)?;
        }
    }
    Ok(rows.values())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(event_delta, m)?)?;
    m.add_function(wrap_pyfunction!(merge_run_events, m)?)
}
