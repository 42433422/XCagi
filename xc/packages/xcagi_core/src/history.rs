//! Reconcile by committed identity before considering local order, as in
//! Codex history/reconciled_retained_context. XCAGI has separate evidence
//! families and the locked SQL run is the only source of committed ordinals.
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

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{
        exceptions::PyValueError,
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString, PyTuple},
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
                    layout.same_event(e, old)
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

    /// Discard provisional ordinals on newly seen rows only. A failed write
    /// may already have numbered a different suffix in the caller's snapshot.
    #[pyfunction]
    fn merge_run_events<'py>(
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
            |e| deepcopy.call1((e,)),
            |e| e.setattr(intern!(py, "sequence"), 0),
        )?;
        Ok(rows.values())
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(event_delta, m)?)?;
        m.add_function(wrap_pyfunction!(merge_run_events, m)?)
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
