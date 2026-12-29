//! Walk only protocol result fields. Generic business rows (orders, sheets,
//! customers) must never create or settle a task by reporting their own status.
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PyType},
};
use std::collections::HashSet;

// A native read-only assessment may reject its subject. Preserve the status
// if it also attests execution, even when an explicit marker is null.
#[rustfmt::skip]
fn evidence(key: &str, business: bool) -> bool {
    match key {
        "success" | "ok" | "error" => business,
        "agent_run_id" | "run_id" | "agent_status" | "run_status" | "execution" | "effect"
        | "committed" | "unknown" | "in_flight" | "approval_request_id" => !business,
        "outcome" | "execution_state" | "execution_status" | "execution_outcome" | "exit_status"
        | "outcome_unknown" | "reconciliation_required" | "requires_reconciliation" | "requires_token"
        | "pending_approval" | "needs_user_input" | "task_id" | "execution_id" => true,
        _ => false,
    }
}

use crate::outcomes::{Outcome, Receipt};
use serde_json::{json, Value};
use std::borrow::Cow;

const OVERFLOW: &str = "任务结果层级超限，需核对原结果";
enum Source<R> {
    Root,
    Wrapper,
    HostStep,
    Handler,
    Data(R),
    Native(R),
}
struct Walk<R> {
    pending: Vec<(R, Source<R>)>,
    expand: Option<(R, Source<R>)>,
    seen: HashSet<usize>,
    start: usize,
    execution: bool,
    saw_execution: bool,
    recheck: Option<R>,
    read_only_verdict: bool,
}

trait Envelope: Receipt {
    type Stored;
    type Projected;
    type Steps;
    fn store(self) -> Self::Stored;
    fn identity(&self) -> usize;
    fn host(&self, steps: &Self::Steps) -> Result<bool, Self::Error>;
    fn direct(&self) -> Result<bool, Self::Error>;
    fn empty_list(&self) -> Result<bool, Self::Error>;
    fn differs(&self, other: &Self) -> Result<bool, Self::Error>;
    fn has_evidence(&self, business: bool) -> bool;
    fn project(self, mask: Option<bool>) -> Result<Self::Projected, Self::Error>;
    fn unresolved(&self, overflow: bool) -> Result<Self::Projected, Self::Error>;
    fn execution_unknown(&self, steps: &Self::Steps) -> Result<bool, Self::Error>;
}

impl<S> Walk<S> {
    fn new(data: S, execution: bool, recheck: Option<S>) -> Self {
        Self {
            pending: vec![(data, Source::Root)],
            expand: None,
            seen: HashSet::new(),
            start: 0,
            execution,
            saw_execution: false,
            recheck,
            read_only_verdict: false,
        }
    }
    fn next<R: Envelope<Stored = S>>(
        &mut self,
        load: impl Fn(&S) -> R,
        steps: &R::Steps,
    ) -> Result<Option<R::Projected>, R::Error> {
        if let Some((row, source)) = self.expand.take() {
            self.children(load(&row), source, steps)?;
        }
        while let Some((stored, source)) = self.pending.pop() {
            if matches!(source, Source::HostStep) {
                self.start = self.seen.len()
            }
            let row = load(&stored);
            if !self.seen.insert(row.identity()) {
                continue;
            }
            if self.seen.len() - self.start > 256 {
                self.pending.clear();
                self.read_only_verdict = false;
                return row.unresolved(true).map(Some);
            }
            let business = match &source {
                Source::Data(parent) => Some((load(parent), true)),
                Source::Native(parent) => Some((load(parent), false)),
                _ => None,
            };
            let mask = if let Some((parent, business)) = business {
                if hide_status(&row, &parent, business)? {
                    self.read_only_verdict |= !business;
                    (!row.has_evidence(business)).then_some(business)
                } else {
                    None
                }
            } else {
                None
            };
            self.expand = Some((stored, source));
            return row.project(mask).map(Some);
        }
        // A safe verdict about the subject cannot settle an uncertain execution.
        if let Some(root) = self.recheck.take().filter(|_| self.read_only_verdict) {
            let row = load(&root);
            if row.execution_unknown(steps)? {
                return row.unresolved(false).map(Some);
            }
        }
        Ok(None)
    }
    fn children<R: Envelope<Stored = S>>(
        &mut self,
        row: R,
        source: Source<S>,
        steps: &R::Steps,
    ) -> Result<(), R::Error> {
        use Source::*;
        let start = self.pending.len();
        let mut push = |v: R, kind| {
            if v.is_object() {
                self.pending.push((v.store(), kind));
            }
        };
        macro_rules! children {
            ($($key:literal => $kind:expr),+ $(,)?) => {
                $(if let Some(v) = row.get($key)? { push(v, $kind); })+
            }
        }
        children!(
            "result" => Wrapper,
            "output" => if matches!(source, Handler) { Native(row.clone().store()) } else { Wrapper },
            "data" => Data(row.clone().store()),
            "payload" => Wrapper,
            "final_output" => Wrapper,
            "business_result" => Wrapper,
            "chat_payload" => Wrapper,
        );
        if self.execution {
            if let Some(summary) = row.get("execution")? {
                self.saw_execution |= summary.is_object();
                push(summary, Wrapper);
            }
        }
        for key in ["outputs", "node_outputs"] {
            let Some(values) = row.get(key)? else {
                continue;
            };
            let host = values.is_list() && matches!(source, Root) && values.host(steps)?;
            let handler =
                values.is_list() && key == "outputs" && row.field("handlers")?.direct()?;
            values.visit_children(|v| {
                push(
                    v,
                    if host {
                        HostStep
                    } else if handler {
                        Handler
                    } else {
                        Wrapper
                    },
                )
            });
        }
        for key in ["tool_records", "legacy_tool_records", "_tool_records"] {
            if let Some(rows) = row.get(key)? {
                rows.any(|entry| {
                    if let Some(value) = entry.get("output")? {
                        push(value, Wrapper)
                    }
                    Ok(false)
                })?;
            }
        }
        self.pending[start..].reverse();
        Ok(())
    }
}

fn hide_status<R: Envelope>(row: &R, parent: &R, business: bool) -> Result<bool, R::Error> {
    if business {
        for key in ["run_id", "agent_run_id"] {
            if let Some(id) = row.get(key)? {
                if id.truthy()?
                    && id.differs(&parent.field("run_id")?)?
                    && id.differs(&parent.field("agent_run_id")?)?
                {
                    return Ok(false);
                }
            }
        }
        return Ok(true);
    }
    Ok(parent.field("handler")?.equals("direct_python")?
        && parent.yes("read_only")?
        && parent.yes("ok")?
        && row.yes("ok")?
        && row.yes("read_only")?
        && row.field("side_effects")?.empty_list()?
        && matches!(row.field("status")?.string(), Some("rejected" | "blocked")))
}

impl<'a> Envelope for &'a Value {
    type Stored = Self;
    type Projected = Cow<'a, Value>;
    type Steps = Option<&'a Value>;
    fn store(self) -> Self {
        self
    }
    fn identity(&self) -> usize {
        std::ptr::from_ref(*self) as usize
    }
    fn host(&self, steps: &Self::Steps) -> Result<bool, Self::Error> {
        Ok(steps.is_some_and(|v| std::ptr::eq(v, *self)))
    }
    fn direct(&self) -> Result<bool, Self::Error> {
        Ok(self
            .as_array()
            .is_some_and(|v| v.len() == 1 && v[0] == "direct_python"))
    }
    fn empty_list(&self) -> Result<bool, Self::Error> {
        Ok(self.as_array().is_some_and(Vec::is_empty))
    }
    fn differs(&self, other: &Self) -> Result<bool, Self::Error> {
        Ok(self != other)
    }
    fn has_evidence(&self, business: bool) -> bool {
        self.as_object()
            .is_some_and(|m| m.keys().any(|k| evidence(k, business)))
    }
    fn project(self, mask: Option<bool>) -> Result<Self::Projected, Self::Error> {
        let Some(business) = mask.filter(|business| {
            self.get("status").is_some() || *business && self.get("state").is_some()
        }) else {
            return Ok(Cow::Borrowed(self));
        };
        let mut view = self.clone();
        if let Some(obj) = view.as_object_mut() {
            obj.shift_remove("status");
            if business {
                obj.shift_remove("state");
            }
        }
        Ok(Cow::Owned(view))
    }
    fn unresolved(&self, overflow: bool) -> Result<Self::Projected, Self::Error> {
        Ok(Cow::Owned(if overflow {
            json!({"error":OVERFLOW,"requires_reconciliation":true})
        } else {
            json!({"requires_reconciliation":true})
        }))
    }
    fn execution_unknown(&self, steps: &Self::Steps) -> Result<bool, Self::Error> {
        let mut rows = Envelopes::new(self, true);
        rows.steps = *steps;
        let rows: Vec<_> = rows.collect();
        Ok(
            Outcome::scan(rows.iter().map(|v| Ok(v.as_ref())), false, true)?
                .project()
                .2,
        )
    }
}

pub struct Envelopes<'a> {
    walk: Walk<&'a Value>,
    steps: Option<&'a Value>,
}
impl<'a> Envelopes<'a> {
    pub fn new(output: &'a Value, execution: bool) -> Self {
        Self {
            walk: Walk::new(output, execution, (!execution).then_some(output)),
            steps: None,
        }
    }
    /// Only a trusted host may identify a separately budgeted root collection.
    pub fn with_host_steps(mut self, steps: &'a Value) -> Self {
        self.steps = Some(steps);
        self
    }
    pub fn read_only_verdict(&self) -> bool {
        self.walk.read_only_verdict
    }
}
impl<'a> Iterator for Envelopes<'a> {
    type Item = Cow<'a, Value>;
    fn next(&mut self) -> Option<Self::Item> {
        self.walk.next(|v| *v, &self.steps).unwrap()
    }
}

pub(crate) fn records(output: &Value, execution: bool) -> Vec<Cow<'_, Value>> {
    Envelopes::new(output, execution).collect()
}

#[cfg(feature = "python")]
impl<'py> Envelope for Bound<'py, PyAny> {
    type Stored = Py<PyAny>;
    type Projected = Self;
    type Steps = Bound<'py, PyType>;
    fn store(self) -> Self::Stored {
        self.unbind()
    }
    fn identity(&self) -> usize {
        self.as_ptr() as usize
    }
    fn host(&self, steps: &Self::Steps) -> PyResult<bool> {
        self.is_instance(steps)
    }
    fn direct(&self) -> PyResult<bool> {
        self.eq(vec!["direct_python"])
    }
    fn empty_list(&self) -> PyResult<bool> {
        self.eq(PyList::empty(self.py()))
    }
    fn differs(&self, other: &Self) -> PyResult<bool> {
        self.ne(other)
    }
    fn has_evidence(&self, business: bool) -> bool {
        self.cast::<PyDict>().is_ok_and(|r| {
            r.iter()
                .any(|(k, _)| k.extract::<&str>().is_ok_and(|k| evidence(k, business)))
        })
    }
    fn project(self, mask: Option<bool>) -> PyResult<Self> {
        let Some(business) = mask else {
            return Ok(self);
        };
        let row = self.cast::<PyDict>()?.copy()?;
        for key in [intern!(self.py(), "status"), intern!(self.py(), "state")]
            .into_iter()
            .take(1 + usize::from(business))
        {
            if row.contains(key)? {
                row.del_item(key)?
            }
        }
        Ok(row.into_any())
    }
    fn execution_unknown(&self, steps: &Self::Steps) -> PyResult<bool> {
        let mut walk = Walk::new(self.clone().unbind(), true, None);
        let rows =
            std::iter::from_fn(|| walk.next(|v| v.bind(self.py()).clone(), steps).transpose());
        Ok(Outcome::scan(rows, false, true)?.project().2)
    }
    fn unresolved(&self, overflow: bool) -> PyResult<Self> {
        let row = PyDict::new(self.py());
        if overflow {
            row.set_item("error", OVERFLOW)?;
        }
        row.set_item("requires_reconciliation", true)?;
        Ok(row.into_any())
    }
}

#[cfg(feature = "python")]
#[pyclass(module = "xcagi_core")]
pub(crate) struct ResultEnvelopes {
    walk: Walk<Py<PyAny>>,
    steps: Py<PyType>,
}
#[cfg(feature = "python")]
#[pymethods]
impl ResultEnvelopes {
    #[new]
    #[pyo3(signature=(data, steps, execution, *, reconcile=false))]
    fn new(data: Bound<'_, PyDict>, steps: Py<PyType>, execution: bool, reconcile: bool) -> Self {
        let data = data.into_any();
        let recheck = (reconcile && !execution).then(|| data.clone().unbind());
        Self {
            walk: Walk::new(data.unbind(), execution, recheck),
            steps,
        }
    }
    #[getter]
    fn read_only_verdict(&self) -> bool {
        self.walk.read_only_verdict
    }
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }
    fn __next__<'py>(&mut self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        self.walk.next(|v| v.bind(py).clone(), self.steps.bind(py))
    }
}

// A summary can make the outcome unknown, but cannot impose a wait on its
// parent. Rewalk without summaries only when those views can differ. Defer
// hashing malformed effects so an uncertain result still wins over a type error.
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn queue_pending<'py>(
    data: &Bound<'py, PyDict>,
    steps: &Bound<'py, PyType>,
    check: bool,
) -> PyResult<Option<&'static str>> {
    let mut walk = Walk::new(data.clone().into_any().unbind(), true, None);
    let rows = std::iter::from_fn(|| {
        walk.next(|row| row.bind(data.py()).clone(), steps)
            .transpose()
    });
    let facts = Outcome::scan(rows, false, true)?;
    let (_, pending, unknown, _) = facts.project();
    Ok(if unknown {
        None
    } else if !check {
        Some("")
    } else if walk.saw_execution || facts.unchecked_effect {
        Some(
            Outcome::scan(python_rows(data, steps, false), true, true)?
                .project()
                .1,
        )
    } else {
        Some(pending)
    })
}

#[cfg(feature = "python")]
pub(crate) fn python_rows<'p>(
    data: &Bound<'p, PyDict>,
    steps: &Bound<'p, PyType>,
    execution: bool,
) -> impl Iterator<Item = PyResult<Bound<'p, PyAny>>> + 'p {
    let mut walk = ResultEnvelopes::new(data.clone(), steps.clone().unbind(), execution, true);
    let py = data.py();
    std::iter::from_fn(move || walk.__next__(py).transpose())
}

#[test]
fn read_only_subject_is_not_execution_evidence() {
    let mut output = json!({
        "handlers":["direct_python"],
        "outputs":[{"handler":"direct_python","ok":true,"read_only":true,
            "output":{"ok":true,"read_only":true,"side_effects":[],"status":"rejected"}}]
    });
    assert!(records(&output, false)[2].get("status").is_none());
    output["execution"] = json!({"status":"timed_out"});
    assert!(crate::outcomes::execution_facts(&output, false).2);
    let batch = json!({"outputs":vec![json!({}); 257]});
    assert!(records(&batch, false).last().unwrap()["requires_reconciliation"] == true);
    assert_eq!(
        Envelopes::new(&batch, false)
            .with_host_steps(&batch["outputs"])
            .count(),
        258
    );
}
