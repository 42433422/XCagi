//! Reconcile by committed identity before considering local order, as in
//! Codex history/reconciled_retained_context. XCAGI has separate evidence
//! families and the locked SQL run is the only source of committed ordinals.
pub mod commit;
pub mod evidence;
use indexmap::IndexMap;
use std::hash::Hash;

/// One ordered index per evidence family. Native keys use IndexMap, while
/// the host preserves Python hashing and equality without a second table.
pub trait Index<K, T, E> {
    fn size(&self) -> usize;
    fn lookup(&self, key: &K) -> Result<Option<T>, E>;
    fn put(&mut self, key: K, value: T) -> Result<(), E>;
    fn has(&self, key: &K) -> Result<bool, E> {
        Ok(self.lookup(key)?.is_some())
    }
}

impl<K: Eq + Hash, T: Clone, E> Index<K, T, E> for IndexMap<K, T> {
    fn size(&self) -> usize {
        self.len()
    }
    fn lookup(&self, key: &K) -> Result<Option<T>, E> {
        Ok(self.get(key).cloned())
    }
    fn put(&mut self, key: K, value: T) -> Result<(), E> {
        self.insert(key, value);
        Ok(())
    }
    fn has(&self, key: &K) -> Result<bool, E> {
        Ok(self.contains_key(key))
    }
}

#[derive(Default)]
pub struct Protection {
    pub changed: bool,
    pub missing: bool,
    pub lifecycle: bool,
    pub retain: bool,
}

#[derive(Debug, PartialEq)]
pub enum Delta<T> {
    Rows(Vec<T>),
    Changed,
    Missing,
}

impl Protection {
    pub fn select<T, K, E, M: Index<K, T, E>>(
        &self,
        (mut originals, mut seen): (M, M),
        previous: impl IntoIterator<Item = T>,
        incoming: impl IntoIterator<Item = T>,
        key: impl Fn(&T) -> Result<K, E>,
        matches: impl Fn(&T) -> Result<bool, E>,
        same: impl Fn(&T, &T) -> Result<bool, E>,
    ) -> Result<Delta<T>, E> {
        let protected = self.changed || self.missing || self.lifecycle;
        for row in previous {
            if !protected || matches(&row)? {
                originals.put(key(&row)?, row)?;
            }
        }
        let mut additions = Vec::new();
        for row in incoming {
            if self.retain {
                if !matches(&row)? || originals.has(&key(&row)?)? {
                    additions.push(row);
                }
            } else if originals.size() == 0 || !protected {
                if matches(&row)? && !originals.has(&key(&row)?)? {
                    additions.push(row);
                }
            } else {
                let id = key(&row)?;
                if let Some(original) = originals.lookup(&id)? {
                    let verify = if self.lifecycle {
                        matches(&row)?
                    } else {
                        self.changed
                    };
                    if verify && !same(&row, &original)? {
                        return Ok(Delta::Changed);
                    }
                    if self.missing {
                        seen.put(id, row)?;
                    }
                } else if matches(&row)? {
                    additions.push(row);
                }
            }
        }
        Ok(if self.missing && originals.size() != seen.size() {
            Delta::Missing
        } else {
            Delta::Rows(additions)
        })
    }
}

/// Committed rows win. A failed save can leave provisional ordinals on a
/// different suffix, so only the first occurrence of each new ID is reset.
pub fn merge<T, K, E, M: Index<K, T, E>>(
    mut rows: M,
    previous: impl IntoIterator<Item = T>,
    incoming: impl IntoIterator<Item = T>,
    key: impl Fn(&T) -> Result<K, E>,
    copy: impl Fn(T) -> Result<T, E>,
    reset: impl Fn(&mut T) -> Result<(), E>,
) -> Result<M, E> {
    for row in previous {
        rows.put(key(&row)?, copy(row)?)?;
    }
    for mut row in incoming {
        let id = key(&row)?;
        if !rows.has(&id)? {
            reset(&mut row)?;
            rows.put(id, row)?;
        }
    }
    Ok(rows)
}

use crate::verification::Report;

fn object_or_absent<R: Report>(row: &R, key: &'static str) -> Result<bool, R::Error> {
    Ok(row.get(key)?.is_none_or(|v| v.is_object()))
}

fn identifiers<R: Report>(row: &R, key: &'static str) -> Result<bool, R::Error> {
    let Some(ids) = row.get(key)? else {
        return Ok(true);
    };
    Ok(ids.is_list() && !ids.any(|id| Ok(!id.nonblank()?))?)
}

/// Validate the stored graph as recorded. Never invent a missing dependency
/// or discard an unreadable node before checking a child against its contract.
pub fn readable_plan<R: Report>(plan: &R, required: bool) -> Result<bool, R::Error> {
    if !plan.is_object() || !object_or_absent(plan, "metadata")? {
        return Ok(false);
    }
    let Some(nodes) = plan.get("nodes")? else {
        return Ok(!required);
    };
    if !nodes.is_list() || (required && !nodes.truthy()?) {
        return Ok(false);
    }
    let mut seen = std::collections::HashSet::new();
    Ok(!nodes.any(|node| {
        if !node.is_object() {
            return Ok(true);
        }
        let id = node.field("node_id")?;
        Ok(!id.nonblank()?
            || !seen.insert(id.string().unwrap_or_default().to_owned())
            || !object_or_absent(&node, "params")?
            || !identifiers(&node, "depends_on")?)
    })?)
}

fn saved_plan<R: Report>(row: &R, required: bool) -> Result<bool, R::Error> {
    row.get("plan")?
        .map_or(Ok(!required), |plan| readable_plan(&plan, required))
}

pub fn plan_history<R: Report>(metadata: &R, required: bool) -> Result<bool, R::Error> {
    if !metadata.is_object()
        || !object_or_absent(metadata, "plan_revision")?
        || !saved_plan(metadata, required)?
    {
        return Ok(false);
    }
    let revision = metadata.field("plan_revision")?;
    let history = revision.get("history")?;
    if history.as_ref().is_some_and(|v| !v.is_list()) {
        return Ok(false);
    }
    let count = history.as_ref().map_or(Ok(0), |rows| rows.size())?;
    match revision.get("version")? {
        Some(v) if v.clone().count(0)?.is_none() || (required && !v.index(count)?) => {
            return Ok(false)
        }
        None if required && count != 0 => return Ok(false),
        _ => (),
    }
    if let Some(rows) = history {
        let mut i = 0;
        if rows.any(|entry| {
            if !entry.is_object() || !saved_plan(&entry, required)? {
                return Ok(true);
            }
            if required {
                for (key, expected) in [("base_version", i), ("version", i + 1)] {
                    let version = entry.field(key)?;
                    if !version.integer() || !version.index(expected)? {
                        return Ok(true);
                    }
                }
            }
            i += 1;
            Ok(false)
        })? {
            return Ok(false);
        }
    }
    identifiers(&revision, "superseded_step_ids")
}

fn damaged<R: Report>(row: R) -> Result<bool, R::Error> {
    if !row.is_object() {
        return Ok(true);
    }
    let receipt = row.field("receipt")?;
    if receipt.is_null() {
        return Ok(false);
    }
    if !receipt.is_object() || !object_or_absent(&receipt, "state_dimensions")? {
        return Ok(true);
    }
    if receipt
        .field("state_dimensions")?
        .get("approval_status")?
        .is_some_and(|s| !s.is_string())
    {
        return Ok(true);
    }
    let manifest = receipt.field("result_manifest")?;
    if manifest.is_null() {
        return Ok(false);
    }
    if !manifest.is_object() {
        return Ok(true);
    }
    let Some(sources) = manifest.get("sources")? else {
        return Ok(false);
    };
    Ok(!sources.is_list() || sources.any(|v| Ok(!v.is_object()))?)
}

/// A missing legacy field excludes nothing. Explicitly damaged evidence
/// withholds the entire history instead of silently removing one result.
pub fn result_history<R: Report>(metadata: &R, output: &R) -> Result<bool, R::Error> {
    if !metadata.is_object()
        || !output.is_object()
        || !object_or_absent(metadata, "xiaox_runtime")?
        || !object_or_absent(output, "xiaox_result")?
    {
        return Ok(false);
    }
    let runtime = metadata.field("xiaox_runtime")?;
    if !object_or_absent(&runtime, "calls")? {
        return Ok(false);
    }
    let rows = output.field("xiaox_result")?.get("business_receipts")?;
    if rows.as_ref().is_some_and(|v| !v.is_list()) {
        return Ok(false);
    }
    let mut valid = Ok(true);
    runtime.field("calls")?.visit_children(|row| {
        if matches!(valid, Ok(true)) {
            valid = damaged(row).map(|bad| !bad)
        }
    });
    Ok(valid? && !rows.map_or(Ok(false), |v| v.any(damaged))?)
}

#[test]
fn missing_legacy_fields_and_damaged_revisions_are_distinct() {
    use serde_json::json;
    let mut meta = json!({"plan":{"nodes":[{"node_id":"a"}]},"plan_revision":{"version":1,"history":[{"base_version":0,"version":1,"plan":{"nodes":[{"node_id":"b"}]}}]}});
    assert!(plan_history(&&meta, true).unwrap());
    meta["plan_revision"]["history"][0]["base_version"] = json!(false);
    assert!(!plan_history(&&meta, true).unwrap());
    assert!(plan_history(&&meta, false).unwrap());
    assert!(result_history(&&meta, &&json!({})).unwrap());
    meta["xiaox_runtime"] =
        json!({"calls":{"a":{"receipt":{"result_manifest":{"sources":[null]}}}}});
    assert!(!result_history(&&meta, &&json!({})).unwrap());
}

#[cfg(feature = "python")]
pub(crate) use python::{merge_run_events, register};

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{
        exceptions::PyValueError,
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet, PyString, PyTuple},
    };

    type Item<'py> = Bound<'py, PyAny>;

    impl<'py> Index<Item<'py>, Item<'py>, PyErr> for Bound<'py, PyDict> {
        fn size(&self) -> usize {
            self.len()
        }
        fn lookup(&self, key: &Item<'py>) -> PyResult<Option<Item<'py>>> {
            self.get_item(key)
        }
        fn put(&mut self, key: Item<'py>, value: Item<'py>) -> PyResult<()> {
            self.set_item(key, value)
        }
        fn has(&self, key: &Item<'py>) -> PyResult<bool> {
            self.contains(key)
        }
    }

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
        let previous = previous
            .map(|run| {
                run.getattr(events)?
                    .cast_into::<PyList>()
                    .map_err(PyErr::from)
            })
            .transpose()?;
        let filter = Protection {
            changed: changed.is_some(),
            missing: missing.is_some(),
            lifecycle: lifecycle.is_some(),
            retain,
        };
        let decision = filter.select(
            (PyDict::new(py), PyDict::new(py)),
            previous.iter().flat_map(|rows| rows.iter()),
            run.getattr(events)?.cast::<PyList>()?.iter(),
            |row| row.getattr(id),
            matches,
            |e, old| {
                if let Some(layout) = layout {
                    layout.matches(e, old)
                } else {
                    let dump = intern!(py, "to_dict");
                    e.call_method0(dump)?.eq(old.call_method0(dump)?)
                }
            },
        )?;
        let reason = match decision {
            Delta::Rows(rows) => return Ok(Some(PyList::new(py, rows)?)),
            Delta::Changed => changed,
            Delta::Missing => missing,
        };
        match reason {
            Some(reason) => Err(PyValueError::new_err(reason.to_owned())),
            None => Ok(None),
        }
    }

    // Codex guards updates by thread and expected goal. XCAGI also binds the
    // first owner event and every action issued under the previous hierarchy.
    #[pyfunction]
    fn hierarchy_change<'py>(
        run: &Item<'py>,
        previous: Option<&Item<'py>>,
        cas: bool,
        layout: &crate::record::RecordLayout,
    ) -> PyResult<Option<Item<'py>>> {
        use crate::context::View;
        use crate::runtime_receipts::attr;
        let py = run.py();
        let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
        let old = match previous {
            Some(item) => attr!(item, "metadata").cast_into::<PyDict>()?,
            None => PyDict::new(py),
        };
        let prior = dict_field!(&old, "runtime_hierarchy");
        let owner = dict_field!(&old, "runtime_hierarchy_owner_run_id");
        let revised = intern!(py, "runtime.hierarchy.revised");
        let assigned = intern!(py, "runtime.hierarchy.owner");
        let calls = |data: &Bound<'py, PyDict>| -> PyResult<Item<'py>> {
            let runtime = dict_field!(data, "xiaox_runtime");
            if !runtime.is_truthy()? {
                return Ok(PyDict::new(py).into_any());
            }
            runtime.call_method1(intern!(py, "get"), (intern!(py, "calls"), PyDict::new(py)))
        };
        if !cas {
            restore(
                &meta,
                &old,
                &["runtime_hierarchy_owner_run_id", "runtime_hierarchy"],
            )?;
            if !prior.is_none() || !owner.is_none() {
                let runtime =
                    meta.call_method1("setdefault", ("xiaox_runtime", PyDict::new(py)))?;
                let saved = calls(&old)?;
                let frozen = if saved.is_truthy()? {
                    crate::schema::clone_contract(&saved)?
                } else {
                    PyDict::new(py).into_any()
                };
                runtime.set_item("calls", frozen)?;
                meta.set_item(
                    "reserved_cost_units",
                    old.call_method1("get", ("reserved_cost_units", 0))?,
                )?;
            }
            // A matching id in the other family never confers authority.
            let events = previous
                .map(|v| {
                    v.getattr("events")?
                        .cast_into::<PyList>()
                        .map_err(PyErr::from)
                })
                .transpose()?;
            let retained = Protection {
                changed: true,
                retain: true,
                ..Default::default()
            }
            .select(
                (PyDict::new(py), PyDict::new(py)),
                events.iter().flat_map(|v| v.iter()),
                attr!(run, "events").cast::<PyList>()?.iter(),
                |e| {
                    Ok((attr!(e, "event_type"), attr!(e, "event_id"))
                        .into_pyobject(py)?
                        .into_any())
                },
                |e| {
                    let tag = attr!(e, "event_type");
                    Ok(tag.eq(assigned)? || tag.eq(revised)?)
                },
                |_, _| Ok::<_, PyErr>(false),
            )?;
            if let Delta::Rows(rows) = retained {
                run.setattr("events", PyList::new(py, rows)?)?;
            }
            return Ok(None);
        }
        let delta = |tag, reason: &'static str| {
            event_delta(
                previous,
                run,
                tag,
                Some(reason),
                None,
                false,
                None,
                Some(layout),
                false,
            )?
            .ok_or_else(|| PyValueError::new_err(reason))
        };
        let owners = delta(assigned, "persisted hierarchy owner event cannot change")?;
        let new_owner = dict_field!(&meta, "runtime_hierarchy_owner_run_id");
        if new_owner.ne(&owner)? {
            if !owner.is_none() {
                return Err(PyValueError::new_err(
                    "original hierarchy owner cannot change",
                ));
            }
            let reason = "hierarchy owner requires original root SQL event";
            if owners.len() != 1 {
                return Err(PyValueError::new_err(reason));
            }
            let data = owners.get_item(0)?.getattr("data")?;
            if data
                .call_method1("get", ("root_run_id",))?
                .ne(attr!(run, "run_id"))?
                || data
                    .call_method1("get", ("owner_run_id",))?
                    .ne(&new_owner)?
            {
                return Err(PyValueError::new_err(reason));
            }
        } else if !owners.is_empty() {
            return Err(PyValueError::new_err("duplicate hierarchy owner event"));
        }
        let changes = delta(revised, "persisted hierarchy revision cannot change")?;
        if prior.is_truthy()? {
            let current = calls(&meta)?;
            let current = if current.is_truthy()? {
                current
            } else {
                PyDict::new(py).into_any()
            };
            let originals = calls(&old)?;
            for pair in originals.call_method0(intern!(py, "items"))?.try_iter()? {
                let (id, before): (Item<'py>, Item<'py>) = pair?.extract()?;
                if !before
                    .call_method1(intern!(py, "get"), (intern!(py, "goal_node_id"),))?
                    .is_truthy()?
                {
                    continue;
                }
                let after = current.call_method1(intern!(py, "get"), (id, PyDict::new(py)))?;
                for key in [
                    "goal_node_id",
                    "hierarchy_plan_version",
                    "hierarchy_parent_node_id",
                    "narrowed_allowed_actions",
                    "context_keys",
                    "repair_source_node_ids",
                    "fingerprint",
                    "child_task_id",
                ] {
                    let differs = if after.is_exact_instance_of::<PyDict>()
                        && before.is_exact_instance_of::<PyDict>()
                    {
                        after.field(key)?.ne(before.field(key)?)?
                    } else {
                        after
                            .call_method1("get", (key,))?
                            .ne(before.call_method1("get", (key,))?)?
                    };
                    if differs {
                        return Err(PyValueError::new_err(
                            "issued hierarchy action identity cannot change",
                        ));
                    }
                }
            }
        }
        let current = dict_field!(&meta, "runtime_hierarchy");
        if current.eq(&prior)? {
            if !changes.is_empty() {
                return Err(PyValueError::new_err(
                    "hierarchy revision event requires a committed plan change",
                ));
            }
            return Ok(None);
        }
        if previous.is_none() || current.is_none() || changes.len() != 1 {
            return Err(PyValueError::new_err(
                "hierarchy revision requires the original snapshot CAS and event",
            ));
        }
        changes.get_item(0).map(Some)
    }

    fn restore(meta: &Bound<'_, PyDict>, old: &Bound<'_, PyDict>, keys: &[&str]) -> PyResult<()> {
        for &key in keys {
            match old.get_item(key)? {
                Some(v) if key == "runtime_hierarchy_owner_run_id" && !v.is_none() => {
                    meta.set_item(key, v)?
                }
                Some(v)
                    if !matches!(key, "runtime_hierarchy" | "runtime_hierarchy_owner_run_id")
                        || !v.is_none() =>
                {
                    meta.set_item(key, crate::schema::clone_contract(&v)?)?
                }
                _ if meta.contains(key)? => meta.del_item(key)?,
                _ => {}
            }
        }
        Ok(())
    }

    #[pyfunction]
    fn complexity_changes<'py>(
        run: &Item<'py>,
        previous: &Item<'py>,
        cas: bool,
        layout: &crate::record::RecordLayout,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let rows = event_delta(
            Some(previous),
            run,
            intern!(run.py(), "runtime.complexity."),
            Some("task complexity history cannot change"),
            None,
            true,
            None,
            Some(layout),
            false,
        )?;
        if cas {
            return Ok(rows);
        }
        if rows.is_some_and(|v| !v.is_empty()) {
            return Err(PyValueError::new_err(
                "task complexity observations require the original run CAS",
            ));
        }
        restore(
            run.getattr("metadata")?.cast()?,
            previous.getattr("metadata")?.cast()?,
            &[
                "task_complexity",
                "task_complexity_config",
                "task_complexity_feedback",
                "task_complexity_reassessment",
            ],
        )?;
        Ok(None)
    }

    /// Discard provisional ordinals on newly seen rows only. A failed write
    /// may already have numbered a different suffix in the caller's snapshot.
    #[pyfunction]
    pub(crate) fn merge_run_events<'py>(
        previous: &Bound<'py, PyList>,
        incoming: &Bound<'py, PyList>,
        deepcopy: &Item<'py>,
    ) -> PyResult<Bound<'py, PyList>> {
        let py = incoming.py();
        let rows = merge(
            PyDict::new(py),
            previous.iter(),
            incoming.iter(),
            |e| e.getattr(intern!(py, "event_id")),
            // SQL just decoded a private snapshot. Move those rows directly.
            // Shared stores still provide deepcopy to isolate caller mutations.
            |e| {
                if deepcopy.is_none() {
                    Ok(e)
                } else {
                    deepcopy.call1((e,))
                }
            },
            |e| e.setattr(intern!(py, "sequence"), 0),
        )?;
        Ok(rows.values())
    }

    #[pyfunction(name="readable_plan",signature=(plan,*,required))]
    fn check_plan(plan: &Item<'_>, required: bool) -> PyResult<bool> {
        readable_plan(plan, required)
    }

    #[pyfunction(name="readable_plan_history",signature=(run,*,require_plan=false))]
    fn check_history(run: &Item<'_>, require_plan: bool) -> PyResult<bool> {
        plan_history(&run.getattr(intern!(run.py(), "metadata"))?, require_plan)
    }

    #[pyfunction(name="read_result_history",signature=(run,*,require_plan=false))]
    fn check_results<'py>(
        run: &Item<'py>,
        require_plan: bool,
    ) -> PyResult<Option<(Bound<'py, PySet>, Bound<'py, PyDict>)>> {
        let py = run.py();
        let meta = run.getattr(intern!(py, "metadata"))?;
        if !plan_history(&meta, require_plan)?
            || !result_history(&meta, &run.getattr(intern!(py, "final_output"))?)?
        {
            return Ok(None);
        }
        use crate::context::View;
        let ids = PySet::empty(py)?;
        if let Some(previous) = meta.field("plan_revision")?.get("superseded_step_ids")? {
            for id in previous.cast::<PyList>()? {
                ids.add(id)?
            }
        }
        let calls = meta.field("xiaox_runtime")?.get("calls")?.map_or_else(
            || Ok(PyDict::new(py)),
            |v| v.cast_into::<PyDict>().map_err(PyErr::from),
        )?;
        Ok(Some((ids, calls)))
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        evidence::register(m)?;
        m.add("OBSERVATION_PROTOCOL", commit::python::PROTOCOL)?;
        m.add("OBSERVATION_ENVELOPE", commit::python::KEY)?;
        native_functions!(m;
            check_plan, check_history, check_results, event_delta, merge_run_events, commit::python::stamp_event, commit::python::commit_history,
            hierarchy_change, complexity_changes,
        )
    }
}

#[cfg(test)]
#[test]
fn committed_rows_win_and_changed_evidence_is_rejected() {
    let key = |event: &(u8, u8)| Ok::<_, ()>(event.0);
    let incoming = [(1, 7), (2, 8), (2, 9)];
    let rows = merge(IndexMap::new(), [(1, 3)], incoming, key, Ok, |r| {
        r.1 = 0;
        Ok(())
    })
    .unwrap();
    assert_eq!(rows.into_values().collect::<Vec<_>>(), [(1, 3), (2, 0)]);
    let guard = Protection {
        changed: true,
        ..Default::default()
    };
    assert_eq!(
        guard.select(
            (IndexMap::new(), IndexMap::new()),
            [(1, 3)],
            incoming,
            key,
            |_| Ok(true),
            |a, b| Ok(a == b)
        ),
        Ok(Delta::Changed)
    );
}
