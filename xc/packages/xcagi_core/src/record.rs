//! Persisted run rows. Codex history::RolloutLine also distinguishes absent
//! ordinals from committed order. XCAGI retains its own versioned evidence.
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyList, PySet, PyString, PyTuple},
};

type Obj<'py> = Bound<'py, PyAny>;
type Projection = (Py<PyString>, bool, Option<Py<RecordLayout>>);
type Column = (Py<PyString>, String, Py<PyAny>);

/// The host binds dataclass defaults and legacy converters once, never
/// retaining caller data. Public projection order is independent of ctor order.
#[pyclass(frozen, module = "xcagi_core")]
pub(crate) struct RecordLayout {
    model: Py<PyAny>,
    columns: Vec<Column>,
    projection: Vec<Projection>,
}

#[pymethods]
impl RecordLayout {
    #[new]
    fn new(
        py: Python<'_>,
        model: Py<PyAny>,
        columns: Vec<Column>,
        projection: Vec<Py<PyString>>,
    ) -> PyResult<Self> {
        let nested = PyDict::new(py);
        for (name, rule, layout) in &columns {
            if rule == "children" && layout.bind(py).is_instance_of::<RecordLayout>() {
                nested.set_item(name, layout)?;
            }
        }
        let mut fields = Vec::with_capacity(projection.len());
        for key in projection {
            let optional = key.bind(py) == "sequence";
            let children = nested
                .get_item(&key)?
                .map(|v| v.cast_into::<RecordLayout>().map(Bound::unbind))
                .transpose()?;
            fields.push((key, optional, children));
        }
        Ok(Self {
            model,
            columns,
            projection: fields,
        })
    }
    fn dump<'py>(&self, record: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
        let py = record.py();
        let row = PyDict::new(py);
        for (name, optional, children) in &self.projection {
            let key = name.bind(py);
            let value = record.getattr(key)?;
            if let Some(layout) = children {
                let layout = layout.get();
                let items = PyList::empty(py);
                for child in value.try_iter()? {
                    let child = child?;
                    if child.get_type().is(layout.model.bind(py)) {
                        items.append(layout.dump(&child)?)?;
                    } else {
                        items.append(child.call_method0(intern!(py, "to_dict"))?)?;
                    }
                }
                row.set_item(key, items)?;
            } else if !optional || value.is_truthy()? {
                row.set_item(key, value)?;
            }
        }
        Ok(row)
    }
    fn restore<'py>(&self, data: &Bound<'py, PyDict>) -> PyResult<Obj<'py>> {
        let py = data.py();
        let mut args = Vec::with_capacity(self.columns.len());
        for (name, rule, default) in &self.columns {
            let key = name.bind(py);
            let fallback = default.bind(py);
            let raw = data.get_item(key)?;
            let absent = raw.is_none();
            let mut value = raw.unwrap_or_else(|| py.None().into_bound(py));
            let cell = match rule.as_str() {
                "convert" => fallback.call1((value,))?,
                "status" => fallback.get_item(0)?.call1((if absent {
                    fallback.get_item(1)?
                } else {
                    value
                },))?,
                "raw" => {
                    if value.is_truthy()? {
                        value
                    } else {
                        fallback.clone()
                    }
                }
                "flag" => PyBool::new(py, value.is_truthy()?).to_owned().into_any(),
                "dict" => {
                    if let Ok(map) = value.cast::<PyDict>() {
                        map.copy()?.into_any()
                    } else if value.is_truthy()? {
                        fallback.call1((value,))?
                    } else {
                        PyDict::new(py).into_any()
                    }
                }
                "list" => {
                    if value.is_truthy()? {
                        fallback.call1((value,))?
                    } else {
                        PyList::empty(py).into_any()
                    }
                }
                "rows" | "objects" | "children" => {
                    let dest = PyList::empty(py);
                    if (rule != "rows" || value.is_instance_of::<PyList>()) && value.is_truthy()? {
                        for child in value.try_iter()? {
                            let child = child?;
                            if let Ok(row) = child.cast::<PyDict>() {
                                if rule == "children" {
                                    if let Ok(layout) = fallback.cast::<RecordLayout>() {
                                        dest.append(layout.get().restore(row)?)?;
                                    } else {
                                        // Older bindings supply the declared converter directly.
                                        dest.append(fallback.call1((row,))?)?;
                                    }
                                } else {
                                    dest.append(child)?;
                                }
                            }
                        }
                    }
                    dest.into_any()
                }
                "int" | "count" => {
                    if !value.is_truthy()? {
                        fallback.clone()
                    } else {
                        let num = if value.is_exact_instance_of::<PyInt>() {
                            value
                        } else {
                            py.get_type::<PyInt>().call1((value,))?
                        };
                        if rule == "count" && num.lt(1)? {
                            fallback.clone()
                        } else {
                            num
                        }
                    }
                }
                "factory" => {
                    if value.is_truthy()? {
                        let text = value.str()?;
                        if text.is_truthy()? {
                            text.into_any()
                        } else {
                            fallback.call0()?
                        }
                    } else {
                        fallback.call0()?
                    }
                }
                "result" => {
                    if value.str()? == "failed" {
                        intern!(py, "failed").clone().into_any()
                    } else {
                        fallback.clone()
                    }
                }
                alias => {
                    if !alias.is_empty() && !value.is_truthy()? {
                        value = data
                            .get_item(alias)?
                            .unwrap_or_else(|| py.None().into_bound(py));
                    }
                    if value.is_truthy()? {
                        value.str()?.into_any()
                    } else {
                        fallback.clone()
                    }
                }
            };
            args.push(cell);
        }
        self.model.bind(py).call1(PyTuple::new(py, args)?)
    }
}

/// Even when the cursor is found, a corrupt suffix invalidates the page.
#[pyfunction]
pub(crate) fn event_offset(
    run: &Obj<'_>,
    events: &Bound<'_, PyList>,
    cursor: &Obj<'_>,
) -> PyResult<Option<isize>> {
    let py = events.py();
    let seen = PySet::empty(py)?;
    let mut offset = if cursor.is_truthy()? { None } else { Some(0) };
    for (index, row) in events.iter().enumerate() {
        let owner = row.getattr(intern!(py, "run_id"))?;
        if !owner.is(run) && owner.ne(run)? {
            return Ok(Some(-1));
        }
        let id = row.getattr(intern!(py, "event_id"))?;
        let seq = row.getattr(intern!(py, "sequence"))?;
        seen.add(&id)?;
        if seen.len() != index + 1 || (seq.is_truthy()? && seq.ne(index + 1)?) {
            return Ok(Some(-1));
        }
        if offset.is_none() && id.eq(cursor)? {
            offset = Some((index + 1) as isize);
        }
    }
    Ok(offset)
}

/// Reconcile the same gateway request only. A stale writer may carry its
/// original snapshot but may never reopen a terminal or uncertain request.
#[pyfunction]
pub(crate) fn request_merge_allowed(
    original: &Bound<'_, PyDict>,
    candidate: &Bound<'_, PyDict>,
    cas: bool,
    terminal: &Bound<'_, pyo3::types::PyFrozenSet>,
    digest: &Obj<'_>,
) -> PyResult<bool> {
    use pyo3::exceptions::PyValueError;
    let py = original.py();
    let old = dict_field!(original, "state");
    let new = dict_field!(candidate, "state");
    macro_rules! keys {
        ($($key:literal),+ $(,)?) => { [$(intern!(py,$key)),+] };
    }
    let context = keys!(
        "_context_window",
        "_context_compact_at",
        "_context_input_kind"
    );
    for key in context {
        if candidate.contains(key)? && !original.contains(key)? {
            return Err(PyValueError::new_err(
                "historical context capacity cannot be backfilled",
            ));
        }
    }
    let receipt = intern!(py, "_context_input_receipt");
    if candidate.contains(receipt)? && !original.contains(receipt)? && terminal.contains(&old)? {
        return Err(PyValueError::new_err(
            "historical context usage cannot be backfilled",
        ));
    }
    let changed = |key: &Bound<'_, PyString>| -> PyResult<bool> {
        if let Some(a) = original.get_item(key)? {
            if let Some(b) = candidate.get_item(key)? {
                return a.ne(b);
            }
        }
        Ok(false)
    };
    let identity = keys!(
        "_context_input_receipt",
        "model",
        "provider_id",
        "expected_response_model",
        "gateway_kind",
        "request_group",
        "attempt",
        "started_at",
        "trace_id",
        "route_identity",
        "receipt_scope",
        "receipt_endpoint",
        "purpose",
        "reserved_units",
        "verification_job_id",
        "verification_input_digest",
        "verification_version",
        "inventory_job_id",
        "inventory_input_digest",
        "inventory_phase",
        "inventory_version",
        "inventory_request_digest",
        "inventory_wire_digest",
        "usage_key"
    );
    for key in context.into_iter().chain(identity) {
        if changed(key)? {
            return Err(PyValueError::new_err(
                "model request receipt identity cannot change",
            ));
        }
    }
    if !cas {
        return Ok(false);
    }
    if !terminal.contains(&old)? {
        return Ok(!(old.eq(intern!(py, "unknown"))? && new.eq(intern!(py, "reserved"))?));
    }
    if !terminal.contains(&new)? {
        return Ok(false);
    }
    for key in keys!(
        "state",
        "usage",
        "cost_units",
        "finished_at",
        "verification_response_digest",
        "inventory_response_digest"
    ) {
        if changed(key)? {
            return Err(PyValueError::new_err(
                "terminal model request receipt cannot change",
            ));
        }
    }
    for key in keys!(
        "observed_model",
        "provider_response_id",
        "provider_response_digest",
        "model_identity_verified",
        "gateway_attempts_verified"
    ) {
        if let (Some(a), Some(b)) = (original.get_item(key)?, candidate.get_item(key)?) {
            if !a.is_none()
                && !a.eq(intern!(py, ""))?
                && (b.ne(&a)? || (a.is_instance_of::<PyBool>() && !b.is(&a)))
            {
                return Err(PyValueError::new_err(
                    "terminal model request receipt identity cannot change",
                ));
            }
        }
    }
    for key in keys!(
        "verification_response",
        "inventory_response",
        "reconciled_response",
        "reconciled_rejection"
    ) {
        if let (Some(a), Some(b)) = (original.get_item(key)?, candidate.get_item(key)?) {
            if digest.call1((a,))?.ne(digest.call1((b,))?)? {
                return Err(PyValueError::new_err(
                    "terminal model request receipt response cannot change",
                ));
            }
        }
    }
    Ok(true)
}
