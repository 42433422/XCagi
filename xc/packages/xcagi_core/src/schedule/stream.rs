//! Codex rollout_reconstruction uses the latest surviving checkpoint and
//! tools/parallel prefers a completed call on cancellation. The graph may lag
//! the committed SQL receipt. Only matching pending work may resume in place.
use crate::context::View;
use std::collections::HashSet;
type Ids = HashSet<String>;

pub enum Save {
    Skip,
    Whole,
    Partial(Vec<String>),
}

#[cfg_attr(feature = "python", pyo3::pyclass)]
pub struct WorkflowStream {
    readers: Ids,
    previous: Ids,
    batches: Vec<Vec<String>>,
    saved: Ids,
    position: usize,
}

impl WorkflowStream {
    pub fn start(readers: Ids, executed: Vec<String>, persist: bool) -> Self {
        let position = if persist { executed.len() } else { usize::MAX };
        let previous: Ids = executed.into_iter().collect();
        Self {
            readers,
            saved: previous.clone(),
            previous,
            batches: Vec::new(),
            position,
        }
    }

    // Return None on a plan mismatch, which must never be treated as a retry.
    pub fn recover<V: View>(
        &self,
        initial: &V,
        saved: &V,
        authoritative: bool,
        pending: bool,
        matches: impl FnOnce(&Ids) -> Result<bool, V::Error>,
    ) -> Result<Option<bool>, V::Error> {
        if !saved
            .field("plan_audit")?
            .same(&initial.field("plan_audit")?)?
        {
            return Ok(None);
        }
        Ok(Some(
            !authoritative
                || (pending && !saved.field("failure")?.truthy()? && matches(&self.previous)?),
        ))
    }

    pub fn advance<V: View>(
        &mut self,
        executed: Vec<String>,
        chunk: &V,
        settled: impl Fn(bool, &V) -> Result<bool, V::Error>,
    ) -> Result<Save, V::Error> {
        if self.readers.len() < 2 && executed.len() <= self.position {
            return Ok(Save::Skip);
        }
        let count = executed.len();
        let current: Ids = executed.into_iter().collect();
        if self.readers.len() >= 2 {
            let mut batch: Vec<_> = current.difference(&self.previous).cloned().collect();
            if batch.len() > 1 && batch.iter().all(|id| self.readers.contains(id)) {
                batch.sort_unstable();
                self.batches.push(batch);
            }
        }
        self.previous = current;
        if count <= self.position {
            return Ok(Save::Skip);
        }
        if chunk.field("failure")?.truthy()? {
            // Any unresolved effect preserves the stop, even if a sibling succeeded.
            let mut pending = Ok(false);
            chunk.field("node_outputs")?.visit_children(|v| {
                if matches!(pending, Ok(false)) && v.is_object() {
                    pending = settled(true, &v).map(|ok| !ok);
                }
            });
            if !pending? {
                let mut latest = indexmap::IndexMap::new();
                for result in chunk.field("results")?.list().into_iter().flatten() {
                    if let Some(id) = result.field("node_id")?.string().filter(|s| !s.is_empty()) {
                        latest.insert(id.to_owned(), result);
                    }
                }
                let mut successful = self.saved.clone();
                for (id, row) in latest {
                    let output = row.field("output")?;
                    if output.is_object() && settled(row.field("success")?.is_true(), &output)? {
                        successful.insert(id);
                    }
                }
                if successful.len() == self.saved.len() {
                    return Ok(Save::Skip);
                }
                self.saved = successful;
                self.position = self.saved.len();
                let mut names: Vec<_> = self.saved.iter().cloned().collect();
                names.sort_unstable();
                return Ok(Save::Partial(names));
            }
        }
        self.position = count;
        self.saved = self.previous.clone();
        Ok(Save::Whole)
    }
    pub fn batches(&self) -> &[Vec<String>] {
        &self.batches
    }
}

#[cfg(feature = "python")]
pub(crate) use host::register;
#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::{
        exceptions::PyValueError,
        prelude::*,
        types::{PyBool, PyDict, PyList, PyType},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    type Dict<'p> = Bound<'p, PyDict>;
    fn ids(state: &Obj<'_>, key: &'static str) -> PyResult<Vec<String>> {
        let data = state.field(key)?;
        if !data.truthy()? {
            return Ok(vec![]);
        }
        data.try_iter()?.map(|id| id?.extract()).collect()
    }
    fn lookup<'p>(items: &Obj<'p>, id: &str) -> PyResult<Obj<'p>> {
        if items.truthy()? {
            return items.call_method1("get", (id,));
        }
        Ok(items.py().None().into_bound(items.py()))
    }
    #[pymethods]
    impl WorkflowStream {
        #[new]
        fn new(readers: Ids, initial: &Obj<'_>, persist: bool) -> PyResult<Self> {
            Ok(Self::start(readers, ids(initial, "executed")?, persist))
        }
        fn resume_pending(
            &self,
            initial: &Dict<'_>,
            saved: &Dict<'_>,
            authoritative: bool,
            pending: bool,
            internal: &Obj<'_>,
        ) -> PyResult<bool> {
            self.recover(
                initial.as_any(),
                saved.as_any(),
                authoritative,
                pending,
                |previous| {
                    if ids(saved.as_any(), "executed")?
                        .into_iter()
                        .collect::<Ids>()
                        != *previous
                    {
                        return Ok(false);
                    }
                    let a = saved.as_any().field("node_outputs")?;
                    let b = initial.as_any().field("node_outputs")?;
                    for id in previous {
                        if !lookup(&a, id)?.eq(lookup(&b, id)?)? {
                            return Ok(false);
                        }
                    }
                    for (key, v) in initial.iter() {
                        if !internal.contains(&key)?
                            && !saved
                                .get_item(key)?
                                .unwrap_or_else(|| saved.py().None().into_bound(saved.py()))
                                .eq(v)?
                        {
                            return Ok(false);
                        }
                    }
                    Ok(true)
                },
            )?
            .ok_or_else(|| PyValueError::new_err("原生检查点未绑定当前已审核计划，拒绝恢复"))
        }
        fn observe<'p>(
            &mut self,
            chunk: &Dict<'p>,
            steps: &Bound<'p, PyType>,
            copy: &Obj<'p>,
        ) -> PyResult<Option<Dict<'p>>> {
            let state = chunk.as_any();
            let decision = self.advance(ids(state, "executed")?, state, |ok, out| {
                crate::schedule::routing::settled(PyBool::new(chunk.py(), ok).as_any(), out, steps)
            })?;
            match decision {
                Save::Skip => Ok(None),
                Save::Whole => Ok(Some(chunk.clone())),
                Save::Partial(names) => {
                    let partial = copy.call1((chunk,))?.cast_into::<PyDict>()?;
                    partial.set_item("executed", names)?;
                    let py = chunk.py();
                    let retained = PyDict::new(py);
                    if let Ok(outputs) = partial.as_any().field("node_outputs")?.cast::<PyDict>() {
                        for (id, v) in outputs.iter() {
                            if self.saved.contains(id.extract::<&str>()?) {
                                retained.set_item(id, v)?;
                            }
                        }
                    }
                    partial.set_item("node_outputs", retained)?;
                    partial.set_item("blocked", PyList::empty(py))?;
                    partial.set_item("failure", PyDict::new(py))?;
                    let status = PyDict::new(py);
                    status.set_item("state", "running")?;
                    partial.set_item("workflow_status", status)?;
                    Ok(Some(partial))
                }
            }
        }
        fn take_batches(&mut self) -> Vec<Vec<String>> {
            std::mem::take(&mut self.batches)
        }
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<WorkflowStream>()
    }
}

#[test]
fn stream_retains_committed_receipts_and_unknown_effects() {
    use serde_json::json;
    let ids = |names: &[&str]| names.iter().copied().map(String::from).collect::<Vec<_>>();
    let mut stream = WorkflowStream::start(ids(&["b", "c"]).into_iter().collect(), vec![], true);
    let first = json!({"plan_audit":"approved"});
    let failed = json!({"failure":{"reason":"stop"},"results":[
        {"node_id":"b","success":true,"output":{}},
        {"node_id":"c","success":true,"output":{}},
        {"node_id":"c","success":false,"output":{}}
    ]});
    assert!(stream
        .recover(&&first, &&failed, true, true, |_| unreachable!())
        .unwrap()
        .is_none());
    assert!(matches!(
        stream
            .advance(ids(&["a"]), &&first, |_, _| unreachable!())
            .unwrap(),
        Save::Whole
    ));
    let all = ids(&["a", "c", "b"]);
    assert!(matches!(
        stream.advance(all.clone(),&&failed,|ok,_| Ok(ok)).unwrap(),
        Save::Partial(names) if names == ["a","b"]
    ));
    assert_eq!(stream.batches(), &[ids(&["b", "c"])]);
    assert!(matches!(
        stream
            .advance(all.clone(), &&failed, |ok, _| Ok(ok))
            .unwrap(),
        Save::Skip
    ));
    let unknown = json!({"failure":{"reason":"stop"},"node_outputs":{"c":{"pending":true}}});
    assert!(matches!(
        stream
            .advance(all, &&unknown, |_, v| Ok(v["pending"] != true))
            .unwrap(),
        Save::Whole
    ));
}
