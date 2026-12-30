//! Persisted run rows. Codex history::RolloutLine also distinguishes absent
//! ordinals from committed order. XCAGI retains its own versioned evidence.
use crate::plan::Record;
use serde_json::Value;

/// Always scan the suffix as well. A matched cursor does not make a broken
/// later sequence safe to deliver. Legacy rows may have no ordinal.
fn scan<R: Record>(
    run: &R,
    events: impl IntoIterator<Item = R>,
    cursor: &R,
    mut first: impl FnMut(&R) -> Result<bool, R::Error>,
    ordinal: impl Fn(&R, usize) -> Result<bool, R::Error>,
) -> Result<Option<isize>, R::Error> {
    let mut offset = (!cursor.truthy()?).then_some(0);
    for (index, row) in events.into_iter().enumerate() {
        let Some(owner) = row.attribute("run_id")? else {
            return Ok(Some(-1));
        };
        if !owner.identical(run) && owner.different(run)? {
            return Ok(Some(-1));
        }
        let Some(id) = row.attribute("event_id")? else {
            return Ok(Some(-1));
        };
        let seq = row.attribute("sequence")?;
        if !first(&id)? {
            return Ok(Some(-1));
        }
        if let Some(seq) = seq {
            if seq.truthy()? && !ordinal(&seq, index + 1)? {
                return Ok(Some(-1));
            }
        }
        if offset.is_none() && id.same(cursor)? {
            offset = Some((index + 1) as isize)
        }
    }
    Ok(offset)
}

pub fn event_offset(run: &str, events: &[Value], cursor: Option<&str>) -> Option<isize> {
    let mut seen = std::collections::HashSet::with_capacity(events.len());
    scan(
        &&Value::from(run),
        events,
        &&Value::from(cursor),
        |id| Ok(id.as_str().is_some_and(|s| seen.insert(s))),
        |seq, n| Ok(seq.as_u64() == Some(n as u64)),
    )
    .unwrap()
}

// Build the same field groups once per host. Interned keys avoid a second
// dispatch on every dictionary access during a run snapshot.
macro_rules! columns {
    ($($name:ident: $count:literal => [$($key:literal),+]),+) => {
        struct Columns<K> {$( $name: [K; $count], )+}
        const JSON: Columns<&str> = Columns { $( $name: [$($key),+], )+ };
        #[cfg(feature="python")]
        fn interned(py: pyo3::Python<'_>) -> &'static Columns<pyo3::Py<pyo3::types::PyString>> {
            use pyo3::{sync::PyOnceLock, types::PyString, Py};
            static FIELDS: PyOnceLock<Columns<Py<PyString>>> = PyOnceLock::new();
            FIELDS.get_or_init(py, || Columns {
                $( $name: [$(PyString::intern(py, $key).unbind()),+], )+
            })
        }
    };
}
columns!(
    capacity: 3 => [
        "_context_window", "_context_compact_at", "_context_input_kind"
    ],
    identity: 24 => [
        "_context_input_receipt", "model", "provider_id", "expected_response_model",
        "gateway_kind", "request_group", "attempt", "started_at", "trace_id", "route_identity",
        "receipt_scope", "receipt_endpoint", "purpose", "reserved_units", "verification_job_id",
        "verification_input_digest", "verification_version", "inventory_job_id",
        "inventory_input_digest", "inventory_phase", "inventory_version",
        "inventory_request_digest", "inventory_wire_digest", "usage_key"
    ],
    settled: 6 => [
        "state", "usage", "cost_units", "finished_at", "verification_response_digest",
        "inventory_response_digest"
    ],
    pinned: 5 => [
        "observed_model", "provider_response_id", "provider_response_digest",
        "model_identity_verified", "gateway_attempts_verified"
    ],
    responses: 4 => [
        "verification_response", "inventory_response", "reconciled_response",
        "reconciled_rejection"
    ]
);

/// Request identity is immutable even on stale writes. Only a CAS against the
/// original snapshot may add usage to a settled model request.
fn reconcile<R: Record, K>(
    (original, candidate): (&R, &R),
    keys: &Columns<K>,
    read: impl Fn(bool, &K) -> Result<Option<R>, R::Error>,
    cas: bool,
    terminal: impl Fn(&R) -> Result<bool, R::Error>,
    bool_changed: impl Fn(&R, &R) -> bool,
    body_changed: impl Fn(&R, &R) -> Result<bool, R::Error>,
) -> Result<Result<bool, &'static str>, R::Error> {
    let old = original.field("state")?;
    let new = candidate.field("state")?;
    let added = |key| Ok::<_, R::Error>(read(true, key)?.is_some() && read(false, key)?.is_none());
    for key in &keys.capacity {
        if added(key)? {
            return Ok(Err("historical context capacity cannot be backfilled"));
        }
    }
    if added(&keys.identity[0])? && terminal(&old)? {
        return Ok(Err("historical context usage cannot be backfilled"));
    }
    let changed = |key| {
        if let Some(a) = read(false, key)? {
            if let Some(b) = read(true, key)? {
                return a.different(&b);
            }
        }
        Ok(false)
    };
    for key in keys.capacity.iter().chain(&keys.identity) {
        if changed(key)? {
            return Ok(Err("model request receipt identity cannot change"));
        }
    }
    if !cas {
        return Ok(Ok(false));
    }
    if !terminal(&old)? {
        return Ok(Ok(!(old.equals("unknown")? && new.equals("reserved")?)));
    }
    if !terminal(&new)? {
        return Ok(Ok(false));
    }
    for key in &keys.settled {
        if changed(key)? {
            return Ok(Err("terminal model request receipt cannot change"));
        }
    }
    for key in &keys.pinned {
        if let (Some(a), Some(b)) = (read(false, key)?, read(true, key)?) {
            if !a.is_null() && !a.equals("")? && (b.different(&a)? || bool_changed(&a, &b)) {
                return Ok(Err("terminal model request receipt identity cannot change"));
            }
        }
    }
    for key in &keys.responses {
        if let (Some(a), Some(b)) = (read(false, key)?, read(true, key)?) {
            if body_changed(&a, &b)? {
                return Ok(Err("terminal model request receipt response cannot change"));
            }
        }
    }
    Ok(Ok(true))
}

pub fn request_merge_allowed(
    original: &Value,
    candidate: &Value,
    cas: bool,
) -> Result<bool, &'static str> {
    if !original.is_object() || !candidate.is_object() {
        return Err("model request receipts must be objects");
    }
    reconcile(
        (&original, &candidate),
        &JSON,
        |incoming, k| Ok(if incoming { candidate } else { original }.get(*k)),
        cas,
        |state| {
            Ok(state
                .as_str()
                .is_some_and(crate::lifecycle::terminal_model_state))
        },
        |_, _| false,
        |a, b| Ok(a != b),
    )
    .unwrap()
}

/// Legacy snapshots identify a planning revision by its latest resumed event.
/// New writes must additionally match the question in the original graph.
pub fn planning_event<R: Record>(event: &R) -> Result<Option<R>, R::Error> {
    let Some(kind) = event.attribute("event_type")? else {
        return Ok(None);
    };
    if !kind.equals("run.clarification_resumed")? {
        return Ok(None);
    }
    let Some(data) = event.attribute("data")? else {
        return Ok(None);
    };
    Ok((data.dictionary()? && data.field("kind")?.equals("planning_scope")?).then_some(data))
}

#[derive(Clone, Copy)]
pub struct ActionGuard {
    pub step: bool,
    pub settled: bool,
    pub revising: bool,
    pub locked: bool,
}
impl ActionGuard {
    /// Neither resolved approvals nor a pending preview can overrule an
    /// unresolved effect. The caller checks them only on terminal regression.
    pub fn conflict<R: Record>(
        self,
        status: &R,
        new_status: &R,
        output: &R,
    ) -> Result<(bool, bool), R::Error> {
        let failed = status.equals("failed")?;
        let blocked = failed
            && !(self.step && self.settled)
            && !self.revising
            && (self.locked
                || output.field("outcome")?.equals("unknown")?
                || output.field("reconciliation_required")?.truthy()?);
        let regressed = (status.equals("completed")? || (!self.step && failed))
            && new_status.different(status)?;
        Ok((blocked, regressed))
    }
}

#[test]
fn stale_cursor_and_terminal_receipts_cannot_reopen() {
    use serde_json::json;
    let first = json!({"run_id":"r","event_id":"early","sequence":1});
    let last = json!({"run_id":"r","event_id":"late","sequence":3});
    assert_eq!(event_offset("r", &[first, last], Some("early")), Some(-1));
    let old = json!({"state":"completed","observed_model":"frozen","usage":{"tokens":9}});
    assert_eq!(request_merge_allowed(&old, &old, false), Ok(false));
    assert_eq!(
        request_merge_allowed(&old, &json!({"state":"reserved"}), true),
        Ok(false)
    );
    assert!(request_merge_allowed(
        &old,
        &json!({"state":"completed","usage":{"tokens":8}}),
        true
    )
    .is_err());
    assert!(request_merge_allowed(&old, &json!({"_context_window":500}), false).is_err());
    let guard = ActionGuard {
        step: false,
        locked: false,
        revising: false,
        settled: true,
    };
    assert_eq!(
        guard.conflict(
            &&json!("failed"),
            &&json!("completed"),
            &&json!({"outcome":"unknown"})
        ),
        Ok((true, true))
    );
}

#[cfg(feature = "python")]
pub(crate) use python::{
    merge_actions, register, request_merge_allowed as python_request_merge_allowed, RecordLayout,
};

#[cfg(feature = "python")]
mod python {
    use super::{reconcile, scan, ActionGuard};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBool, PyDict, PyInt, PyList, PySet, PyString, PyTuple},
    };

    type Obj<'py> = Bound<'py, PyAny>;
    enum Field {
        Plain,
        Sequence,
        Children(Option<Py<RecordLayout>>, bool),
        Snapshot(Py<PyAny>),
        Computed(Py<PyAny>),
        Date,
        Number,
        Json(Py<PyAny>, bool),
    }
    type Column = (Py<PyString>, String, Py<PyAny>);

    /// The host binds dataclass defaults and legacy converters once, never
    /// retaining caller data. Public projection order is independent of ctor order.
    #[pyclass(frozen, module = "xcagi_core")]
    pub(crate) struct RecordLayout {
        model: Py<PyAny>,
        columns: Vec<Column>,
        projection: Vec<(Py<PyString>, Field)>,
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
            let copy = PyDict::new(py);
            for (name, rule, layout) in &columns {
                if matches!(rule.as_str(), "children" | "plan_nodes")
                    && layout.bind(py).is_instance_of::<RecordLayout>()
                {
                    nested.set_item(name, (layout, rule == "plan_nodes"))?;
                } else if matches!(rule.as_str(), "snapshot" | "snapshot_list") {
                    copy.set_item(name, layout)?;
                }
            }
            let mut fields = Vec::with_capacity(projection.len());
            for key in projection {
                let field = if let Some(value) = nested.get_item(&key)? {
                    let (layout, strict) = value.extract()?;
                    Field::Children(Some(layout), strict)
                } else if let Some(copy) = copy.get_item(&key)? {
                    Field::Snapshot(copy.unbind())
                } else if key.bind(py) == "sequence" {
                    Field::Sequence
                } else {
                    Field::Plain
                };
                fields.push((key, field));
            }
            Ok(Self {
                model,
                columns,
                projection: fields,
            })
        }
        /// Read-only projections deliberately have no constructor. Column names are an
        /// allowlist, never discovered from an ORM table or the instance dictionary.
        #[staticmethod]
        fn public(py: Python<'_>, columns: Vec<(String, String, Py<PyAny>)>) -> PyResult<Self> {
            use pyo3::exceptions::PyValueError;
            let mut projection = Vec::with_capacity(columns.len());
            for (name, rule, getter) in columns {
                let field = match rule.as_str() {
                    "" => Field::Plain,
                    "date" => Field::Date,
                    "number" => Field::Number,
                    "array" | "object" => Field::Json(
                        py.import("json")?.getattr("loads")?.unbind(),
                        rule == "array",
                    ),
                    "computed" if getter.bind(py).is_callable() => Field::Computed(getter),
                    "children" => Field::Children(None, false),
                    _ => return Err(PyValueError::new_err("invalid public record rule")),
                };
                projection.push((PyString::intern(py, &name).unbind(), field));
            }
            Ok(Self {
                model: py.None(),
                columns: vec![],
                projection,
            })
        }

        /// Match the same declared projection as dump, including child order and
        /// the absent sequence of legacy events. Mod types own their projection.
        pub(crate) fn matches(&self, left: &Obj<'_>, right: &Obj<'_>) -> PyResult<bool> {
            let py = left.py();
            let model = self.model.bind(py);
            if !model.is_none() && (!left.get_type().is(model) || !right.get_type().is(model)) {
                let dump = intern!(py, "to_dict");
                return left.call_method0(dump)?.eq(right.call_method0(dump)?);
            }
            for (name, field) in &self.projection {
                if !matches!(
                    field,
                    Field::Plain | Field::Sequence | Field::Children(Some(_), false)
                ) {
                    return self.dump(left)?.eq(self.dump(right)?);
                }
                let (a, b) = (left.getattr(name.bind(py))?, right.getattr(name.bind(py))?);
                if let Field::Children(Some(layout), false) = field {
                    let (Ok(xs), Ok(ys)) = (a.cast_exact::<PyList>(), b.cast_exact::<PyList>())
                    else {
                        return self.dump(left)?.eq(self.dump(right)?);
                    };
                    if xs.len() != ys.len() {
                        return Ok(false);
                    }
                    for (x, y) in xs.iter().zip(ys.iter()) {
                        if !layout.get().matches(&x, &y)? {
                            return Ok(false);
                        }
                    }
                } else if !a.is(&b) {
                    if matches!(field, Field::Sequence) {
                        match (a.is_truthy()?, b.is_truthy()?) {
                            (false, false) => continue,
                            (true, true) => (),
                            _ => return Ok(false),
                        }
                    }
                    if !a.eq(b)? {
                        return Ok(false);
                    }
                }
            }
            Ok(true)
        }

        fn dump<'py>(&self, record: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
            use pyo3::types::PyFloat;
            let py = record.py();
            let row = PyDict::new(py);
            for (name, field) in &self.projection {
                let key = name.bind(py);
                let value = match field {
                    Field::Computed(get) => get.bind(py).call1((record,))?,
                    _ => record.getattr(key)?,
                };
                match field {
                    Field::Plain | Field::Computed(_) => row.set_item(key, value)?,
                    Field::Sequence if !value.is_truthy()? => continue,
                    Field::Sequence => row.set_item(key, value)?,
                    Field::Children(layout, strict) => {
                        let items = PyList::empty(py);
                        for child in value.try_iter()? {
                            let child = child?;
                            if let Some(target) = layout.as_ref().map(Py::get).filter(|target| {
                                *strict || child.get_type().is(target.model.bind(py))
                            }) {
                                items.append(target.dump(&child)?)?;
                            } else {
                                items.append(child.call_method0(intern!(py, "to_dict"))?)?;
                            }
                        }
                        row.set_item(key, items)?;
                    }
                    Field::Snapshot(detach) => {
                        if value.is_exact_instance_of::<PyDict>() && !value.is_truthy()? {
                            row.set_item(key, PyDict::new(py))?;
                        } else {
                            row.set_item(key, detach.bind(py).call1((value,))?)?;
                        }
                    }
                    Field::Date if value.is_truthy()? => {
                        row.set_item(key, value.call_method0(intern!(py, "isoformat"))?)?
                    }
                    Field::Date => row.set_item(key, py.None())?,
                    Field::Number if value.is_none() => row.set_item(key, 0.0)?,
                    Field::Number => {
                        row.set_item(key, py.get_type::<PyFloat>().call1((value,))?)?
                    }
                    Field::Json(load, _) if value.is_truthy()? => {
                        row.set_item(key, load.bind(py).call1((value,))?)?
                    }
                    Field::Json(_, true) => row.set_item(key, PyList::empty(py))?,
                    Field::Json(_, false) => row.set_item(key, PyDict::new(py))?,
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
                    "required" => data.as_any().get_item(key)?,
                    "literal" => value,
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
                    "dict" | "snapshot" => {
                        if let Ok(map) = value.cast::<PyDict>() {
                            map.copy()?.into_any()
                        } else if value.is_truthy()? {
                            py.get_type::<PyDict>().call1((value,))?
                        } else {
                            PyDict::new(py).into_any()
                        }
                    }
                    "list" | "snapshot_list" => {
                        if value.is_truthy()? {
                            fallback.call1((value,))?
                        } else {
                            PyList::empty(py).into_any()
                        }
                    }
                    "rows" | "objects" | "children" | "plan_nodes" => {
                        let dest = PyList::empty(py);
                        if (rule != "rows" || value.is_instance_of::<PyList>())
                            && value.is_truthy()?
                        {
                            for child in value.try_iter()? {
                                let child = child?;
                                // Invalid graph members must never disappear during restore.
                                if rule == "plan_nodes" {
                                    let layout = fallback.cast::<RecordLayout>()?;
                                    dest.append(layout.get().restore(child.cast::<PyDict>()?)?)?;
                                } else if let Ok(row) = child.cast::<PyDict>() {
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

    #[pyfunction]
    fn event_offset<'py>(
        run: &Obj<'py>,
        events: &Bound<'py, PyList>,
        cursor: &Obj<'py>,
    ) -> PyResult<Option<isize>> {
        let seen = PySet::empty(events.py())?;
        scan(
            run,
            events.iter(),
            cursor,
            |id| {
                let n = seen.len();
                seen.add(id)?;
                Ok(seen.len() != n)
            },
            |seq, n| Ok(!seq.ne(n)?),
        )
    }

    #[pyfunction]
    pub(crate) fn request_merge_allowed<'py>(
        original: &Bound<'py, PyDict>,
        candidate: &Bound<'py, PyDict>,
        cas: bool,
        terminal: &Bound<'py, pyo3::types::PyFrozenSet>,
        digest: &Obj<'py>,
    ) -> PyResult<bool> {
        reconcile(
            (original.as_any(), candidate.as_any()),
            super::interned(original.py()),
            |incoming, k| {
                if incoming { candidate } else { original }.get_item(k.bind(original.py()))
            },
            cas,
            |s| terminal.contains(s),
            |a, b| a.is_instance_of::<PyBool>() && !b.is(a),
            |a, b| digest.call1((a,))?.ne(digest.call1((b,))?),
        )?
        .map_err(pyo3::exceptions::PyValueError::new_err)
    }

    /// Preserve the caller's live action objects. A delayed writer can contribute
    /// a new attempt, but cannot turn an unresolved failure into a completed action.
    #[pyfunction]
    pub(crate) fn merge_actions<'py>(
        previous: &Obj<'py>,
        run: &Obj<'py>,
        latest: &Bound<'py, PyDict>,
        revising: bool,
        settled: bool,
        preview: &Obj<'py>,
        restore: &Obj<'py>,
    ) -> PyResult<()> {
        let py = previous.py();
        let old = previous.getattr(intern!(py, "metadata"))?;
        let old = old.cast::<PyDict>()?;
        let recovery = dict_field!(old, "recovery");
        let locked = dict_field!(old, "non_retryable").is_truthy()?
            || (recovery.is_truthy()?
                && dict_field!(recovery.cast::<PyDict>()?, "state")
                    .eq("manual_reconciliation_required")?);
        let mut approvals = None;
        for (step, field, key) in [
            (true, intern!(py, "steps"), intern!(py, "step_id")),
            (false, intern!(py, "tool_calls"), intern!(py, "call_id")),
        ] {
            let incoming = PyDict::new(py);
            for item in run.getattr(field)?.cast::<PyList>()? {
                incoming.set_item(item.getattr(key)?, item)?;
            }
            let combined = PyDict::new(py);
            for item in previous.getattr(field)?.cast::<PyList>()? {
                let id = item.getattr(key)?;
                let Some(next) = incoming.get_item(&id)? else {
                    combined.set_item(id, restore.call1((item, py.None(), step))?)?;
                    continue;
                };
                incoming.del_item(&id)?;
                let status = item.getattr(intern!(py, "status"))?;
                let output = item.getattr(intern!(py, "output"))?;
                let output = output.cast::<PyDict>()?;
                let new_status = next.getattr(intern!(py, "status"))?;
                let (blocked, mut regressed) = ActionGuard {
                    step,
                    settled,
                    revising,
                    locked,
                }
                .conflict(&status, &new_status, output.as_any())?;
                if regressed && crate::verification::flag(output, "pending_approval", true)? {
                    if approvals.is_none() {
                        let mut resolved = vec![];
                        for event in run.getattr("events")?.cast::<PyList>()? {
                            if event.getattr("event_type")?.eq("approval.resolved")? {
                                let data = event.getattr("data")?;
                                resolved.push(dict_field!(
                                    data.cast::<PyDict>()?,
                                    "approval_request_id"
                                ));
                            }
                        }
                        approvals = Some(resolved);
                    }
                    if let Some(a) = crate::verification::child(output, "approval")? {
                        if let Some(ids) = a.get_item("approval_request_ids")? {
                            for resolved in approvals.iter().flatten() {
                                if ids.contains(resolved)? {
                                    regressed = false;
                                    break;
                                }
                            }
                        }
                    }
                }
                if regressed && step && new_status.eq("waiting_user")? {
                    if let Some(call) = latest.get_item(&id)? {
                        regressed = next.getattr("output")?.ne(call.getattr("output")?)?
                            || next
                                .getattr("params")?
                                .ne(preview.call1((previous, &item, call))?)?;
                    }
                }
                if blocked || regressed {
                    restore.call1((item, &next, step))?;
                }
                combined.set_item(id, next)?;
            }
            combined.call_method1("update", (incoming,))?;
            run.setattr(field, combined.values())?;
        }
        Ok(())
    }

    // Keep the mapper’s original identifiers, including legacy non-UTF8 Python
    // strings. All attempts contribute to authority, even a previously denied Mod.
    type Identity<'py> = (Obj<'py>, Obj<'py>, Obj<'py>, Obj<'py>, Obj<'py>);

    type Scope<'py> = (Obj<'py>, Obj<'py>, Obj<'py>);

    // Legacy runs may lack a Mod, never an owner or tenant check.
    #[pyfunction]
    fn run_scope_owned(actor: Scope<'_>, run: Scope<'_>) -> PyResult<bool> {
        Ok(run.1.eq(&actor.1)? && owner_and_mod(&actor, &run)?)
    }

    fn owner_and_mod(actor: &Scope<'_>, run: &Scope<'_>) -> PyResult<bool> {
        Ok(run.0.eq(&actor.0)? && (!run.2.is_truthy()? || run.2.eq(&actor.2)?))
    }

    // Check every same-tenant attempt before applying the public page limit.
    // A lazy reader must never be called on another owner's task.
    #[pyfunction]
    fn visible_task_page<'py>(
        tasks: &Obj<'py>,
        actor: Scope<'py>,
        scopes: &Obj<'py>,
    ) -> PyResult<Bound<'py, PyList>> {
        let py = tasks.py();
        let visible = PyList::empty(py);
        let indexed = scopes.cast::<PyDict>().ok();
        'tasks: for task in tasks.try_iter()? {
            let task = task?;
            if task.getattr(intern!(py, "user_id"))?.ne(&actor.0)?
                || task.getattr(intern!(py, "tenant_id"))?.ne(&actor.1)?
            {
                continue;
            }
            let id = task.getattr(intern!(py, "task_id"))?;
            let attempts = match indexed {
                Some(index) => index.get_item(&id)?,
                None => Some(scopes.call1((&id,))?),
            };
            if let Some(attempts) = attempts {
                for row in attempts.try_iter()? {
                    let scope: Scope = row?.extract()?;
                    if scope.1.eq(&actor.1)? && !owner_and_mod(&actor, &scope)? {
                        continue 'tasks;
                    }
                }
            }
            visible.append(task)?;
        }
        Ok(visible)
    }

    #[pyfunction]
    fn task_run_scopes<'py>(rows: &Obj<'py>, wanted: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
        let scopes = PyDict::new(rows.py());
        for item in rows.try_iter()? {
            let (_, task, tenant, user, module): Identity = item?.extract()?;
            if !task.is_truthy()? || (!wanted.is_none() && !wanted.contains(&task)?) {
                continue;
            }
            let scope = (user, tenant, module);
            if let Some(attempts) = scopes.get_item(&task)? {
                attempts.cast::<PyList>()?.append(scope)?;
            } else {
                scopes.set_item(task, PyList::new(rows.py(), [scope])?)?;
            }
        }
        Ok(scopes)
    }

    // Like Codex list_threads_matching, apply scope before the page boundary.
    // A matching historical run without an explicit task still consumes a slot.
    #[pyfunction]
    fn recent_run_refs<'py>(
        rows: &Obj<'py>,
        tenant_id: &Obj<'py>,
        mut limit: usize,
    ) -> PyResult<Bound<'py, PyList>> {
        let refs = PyList::empty(rows.py());
        if limit != 0 {
            for item in rows.try_iter()? {
                let (id, task, tenant, _, _): Identity = item?.extract()?;
                if !tenant_id.is_none() && tenant.ne(tenant_id)? {
                    continue;
                }
                if task.is_truthy()? {
                    refs.append((id, task, tenant))?;
                }
                limit -= 1;
                if limit == 0 {
                    break;
                }
            }
        }
        Ok(refs)
    }

    fn runtime_context<'py>(run: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
        let meta = run.getattr(intern!(run.py(), "metadata"))?;
        let ctx = dict_field!(meta.cast::<PyDict>()?, "runtime_context");
        if ctx.is_truthy()? {
            Ok(ctx.cast_into()?)
        } else {
            Ok(PyDict::new(run.py()))
        }
    }

    // As in Codex collect_resume_override_mismatches, compare authority against
    // the original context. Concurrent tool observations never change ownership.
    #[pyfunction]
    fn same_run_generation<'py>(run: &Obj<'py>, previous: &Obj<'py>) -> PyResult<bool> {
        for key in ["run_id", "user_id", "created_at"] {
            if !run.getattr(key)?.eq(previous.getattr(key)?)? {
                return Ok(false);
            }
        }
        let context = |run: &Obj<'py>| {
            let row = runtime_context(run)?.copy()?;
            for key in [
                "run_id",
                "agent_run_id",
                "untrusted_sources",
                "context_summary",
            ] {
                if row.contains(key)? {
                    row.del_item(key)?;
                }
            }
            Ok::<_, PyErr>(row)
        };
        context(run)?.eq(context(previous)?)
    }

    fn generation<'py>(run: &Obj<'py>) -> PyResult<Obj<'py>> {
        let snapshot = dict_field!(runtime_context(run)?, "_planning_clarification_snapshot");
        if snapshot.is_truthy()? {
            let text = snapshot.str()?;
            if text.is_truthy()? {
                return Ok(text.into_any());
            }
        }
        let events = run.getattr(intern!(run.py(), "events"))?;
        for i in (0..events.len()?).rev() {
            let event = events.get_item(i)?;
            if super::planning_event(&event)?.is_some() {
                return event.getattr("event_id");
            }
        }
        Ok(intern!(run.py(), "").clone().into_any())
    }

    #[pyfunction]
    fn planning_replacement(
        run: &Obj<'_>,
        previous: &Obj<'_>,
        cas: bool,
        waiting: &Obj<'_>,
        digest: &Obj<'_>,
    ) -> PyResult<bool> {
        let current = generation(run)?;
        let prior = generation(previous)?;
        if !(current.is_truthy()? || prior.is_truthy()?) || current.eq(prior)? {
            return Ok(false);
        }
        let denied = || {
            pyo3::exceptions::PyValueError::new_err(
                "planning generation replacement requires the original snapshot CAS",
            )
        };
        if !cas {
            return Err(denied());
        }
        let step = waiting.call1((previous,))?;
        let events = run.getattr("events")?;
        if step.is_none()
            || run.getattr("plan_id")?.ne(previous.getattr("plan_id")?)?
            || run.getattr("tool_calls")?.is_truthy()?
            || dict_field!(runtime_context(run)?, "_planning_clarification_snapshot")
                .ne(digest.call1((previous.call_method0("to_dict")?,))?)?
            || !events.is_truthy()?
        {
            return Err(denied());
        }
        let data = super::planning_event(&events.get_item(-1)?)?.ok_or_else(denied)?;
        if dict_field!(data.cast::<PyDict>()?, "step_id").ne(step.getattr("step_id")?)? {
            return Err(denied());
        }
        Ok(true)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        native_functions!(m; task_run_scopes, recent_run_refs, run_scope_owned, visible_task_page)?;
        m.add_class::<RecordLayout>()?;
        native_functions!(m; merge_actions, request_merge_allowed, event_offset, same_run_generation, planning_replacement)
    }
}
