//! A validated plan has two orders. Schedule in declaration order, propagate
//! failures once in topological order. No tool calls, payloads or leases live here.
pub mod checkpoint;
pub mod occurrence;
pub mod routing;
pub mod settlement;
pub mod stream;
#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(employee_cron_enrollment, m)?)?;
    m.add_function(wrap_pyfunction!(employee_cron_rule_change, m)?)?;
    occurrence::register(m)?;
    checkpoint::register(m)?;
    routing::register(m)?;
    settlement::register(m)?;
    stream::register(m)
}
#[cfg(feature = "python")]
use pyo3::prelude::*;
use std::collections::{HashMap, HashSet};

/// Return displayed enrollment, registration need and confirmation prompt.
/// A previous unrestricted run counts for display only, never as a new grant.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_cron_enrollment(
    enabled: bool,
    monthly: bool,
    prior_requires_registration: Option<bool>,
    registered: Option<bool>,
) -> (bool, bool, bool) {
    let legacy = !monthly && prior_requires_registration == Some(false);
    let required = enabled && !legacy && registered != Some(true);
    let confirm = registered.is_none() && prior_requires_registration.is_some() && !legacy;
    (registered.unwrap_or(legacy), required, confirm)
}

#[test]
fn legacy_display_cannot_outlive_monthly_change_or_revocation() {
    use employee_cron_enrollment as show;
    let legacy = Some(false);
    assert_eq!(show(true, false, legacy, None), (true, false, false));
    assert_eq!(show(true, true, legacy, None), (false, true, true));
    assert!(!show(true, false, legacy, Some(false)).0);
}

/// Compare against the locked job. Avoid materializing an unrequested digest.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_cron_rule_change(
    job: &Bound<'_, PyAny>,
    monthly_rule: &Bound<'_, PyAny>,
    schedule_rule: &Bound<'_, PyAny>,
) -> PyResult<Option<&'static str>> {
    if monthly_rule.ne(job.getattr("monthly_rule")?)? {
        return Ok(Some("monthly"));
    }
    let changed = if schedule_rule.is_none() {
        job.getattr("timezone_explicit")?.is_truthy()?
    } else {
        schedule_rule.ne(job.getattr("schedule_rule")?)?
    };
    Ok(changed.then_some("schedule"))
}

/// Codex tools/parallel.rs shares one lock per execution. The host rechecks
/// permissions before each call. Waiting never holds the Python interpreter.
#[cfg_attr(feature = "python", pyclass(frozen))]
pub struct WorkflowGate(tokio::sync::RwLock<()>);

impl WorkflowGate {
    pub fn bounded(readers: u32) -> Self {
        Self(tokio::sync::RwLock::with_max_readers(
            (),
            readers.clamp(1, 32),
        ))
    }

    pub fn execute<T>(&self, reader: bool, run: impl FnOnce() -> T) -> T {
        if reader {
            let _guard = self.0.blocking_read();
            run()
        } else {
            let _guard = self.0.blocking_write();
            run()
        }
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl WorkflowGate {
    #[new]
    fn new(readers: u32) -> Self {
        Self::bounded(readers)
    }

    #[pyo3(signature=(reader, dispatch, *args))]
    fn invoke<'py>(
        &self,
        py: Python<'py>,
        reader: bool,
        dispatch: Py<PyAny>,
        args: Py<pyo3::types::PyTuple>,
    ) -> PyResult<Py<PyAny>> {
        py.detach(move || {
            self.execute(reader, || {
                Python::attach(|py| dispatch.call1(py, args.into_bound(py)))
            })
        })
    }
}

type Node = (String, Vec<String>, Vec<String>, bool);
#[cfg_attr(feature = "python", pyclass(frozen))]
pub struct WorkflowSchedule {
    nodes: Vec<Node>,
    order: Vec<usize>,
    sources: HashMap<String, Vec<usize>>,
}

impl WorkflowSchedule {
    pub fn new(nodes: Vec<Node>, order: Vec<usize>) -> Self {
        let mut sources = HashMap::<String, Vec<usize>>::new();
        for (i, (_, _, targets, _)) in nodes.iter().enumerate() {
            for t in targets {
                sources.entry(t.clone()).or_default().push(i);
            }
        }
        Self {
            nodes,
            order,
            sources,
        }
    }
}
#[cfg_attr(feature = "python", pymethods)]
impl WorkflowSchedule {
    #[cfg(feature = "python")]
    #[new]
    fn compile(nodes: Vec<Node>, order: Vec<usize>) -> Self {
        Self::new(nodes, order)
    }

    /// Only for validated parallel reader forests. Keep declaration order.
    pub fn forest(&self) -> (Vec<&str>, HashMap<&str, Vec<&str>>) {
        let mut roots = Vec::new();
        let mut edges = HashMap::<&str, Vec<&str>>::new();
        for (id, deps, _, _) in &self.nodes {
            match deps.first() {
                None => roots.push(id.as_str()),
                Some(parent) => edges.entry(parent).or_default().push(id),
            }
        }
        (roots, edges)
    }

    pub fn serial(&self) -> bool {
        !self.sources.is_empty()
            || self
                .nodes
                .iter()
                .any(|(_, deps, _, writer)| *writer || deps.len() > 1)
    }

    pub fn ready(
        &self,
        done: HashSet<String>,
        mut blocked: HashSet<String>,
        selected: HashMap<String, Option<String>>,
    ) -> (Option<&str>, Vec<&str>, bool) {
        let mut skipped = Vec::new();
        loop {
            let before = skipped.len();
            let mut waiting = false;
            for (id, deps, _, _) in &self.nodes {
                if done.contains(id) || blocked.contains(id) {
                    continue;
                }
                if !deps.iter().any(|d| blocked.contains(d)) {
                    if !deps.iter().all(|d| done.contains(d)) {
                        waiting = true;
                        continue;
                    }
                    let Some(sources) = self.sources.get(id) else {
                        return (Some(id), skipped, false);
                    };
                    let mut live = sources
                        .iter()
                        .map(|&i| &self.nodes[i].0)
                        .filter(|s| !blocked.contains(*s));
                    if live.clone().any(|s| !done.contains(s)) {
                        waiting = true;
                        continue;
                    }
                    // Every live parent must have evidence, even if one chose us.
                    if live.clone().any(|s| !selected.contains_key(s)) {
                        return (Some(id), skipped, true);
                    }
                    if live.any(|s| selected[s].as_ref() == Some(id)) {
                        return (Some(id), skipped, false);
                    }
                }
                blocked.insert(id.clone());
                skipped.push(id.as_str());
            }
            if before == skipped.len() {
                return ((!waiting).then_some("__end__"), skipped, false);
            }
        }
    }

    pub fn failure(
        &self,
        failed: &str,
        local: bool,
        mut done: HashSet<String>,
        blocked: HashSet<String>,
    ) -> (bool, Vec<&str>) {
        done.insert(failed.to_owned());
        let mut lost = HashSet::from([failed.to_owned()]);
        if local {
            self.propagate(&mut lost, None);
        }
        let isolated = local
            && self.nodes.iter().all(|(id, _, _, writer)| {
                !writer || lost.contains(id) || done.contains(id) || blocked.contains(id)
            });
        let mut affected: Vec<_> = self
            .nodes
            .iter()
            .map(|n| n.0.as_str())
            .filter(|id| !done.contains(*id) && (!isolated || lost.contains(*id)))
            .collect();
        if isolated {
            affected.sort_unstable()
        }
        (isolated, affected)
    }

    /// A checkpoint already records conditional routing. Only explicit
    /// dependencies propagate here, and a completed node is a barrier.
    pub fn unfinished(
        &self,
        done: HashSet<String>,
        mut blocked: HashSet<String>,
    ) -> (HashSet<String>, Vec<&str>) {
        while self.propagate(&mut blocked, Some(&done)) {}
        let mut pending: Vec<_> = self
            .nodes
            .iter()
            .map(|node| node.0.as_str())
            .filter(|id| !done.contains(*id) && !blocked.contains(*id))
            .collect();
        pending.sort_unstable();
        (blocked, pending)
    }

    pub fn impact(&self, failed: HashSet<String>) -> (HashSet<String>, HashSet<String>) {
        // Revision-only resource and consistency edges can introduce cycles.
        let closure = |mut lost: HashSet<String>| {
            while self.propagate(&mut lost, None) {}
            lost
        };
        let mut roots = failed.clone();
        for id in &failed {
            let mut others = failed.clone();
            others.remove(id);
            if closure(others).contains(id) {
                roots.remove(id);
            }
        }
        if roots.is_empty() {
            roots.clone_from(&failed);
        }
        (roots, closure(failed))
    }
}

impl WorkflowSchedule {
    fn propagate(&self, lost: &mut HashSet<String>, completed: Option<&HashSet<String>>) -> bool {
        let count = lost.len();
        for &i in &self.order {
            let Some((id, deps, _, _)) = self.nodes.get(i) else {
                continue;
            };
            if completed.is_some_and(|done| done.contains(id)) {
                continue;
            }
            if deps.iter().any(|d| lost.contains(d))
                || completed.is_none()
                    && self
                        .sources
                        .get(id)
                        .is_some_and(|s| s.iter().all(|&j| lost.contains(&self.nodes[j].0)))
            {
                lost.insert(id.clone());
            }
        }
        count != lost.len()
    }
}

#[test]
fn alternate_route_needs_evidence_and_cannot_exclude_a_writer() {
    let plan = WorkflowSchedule::new(
        vec![
            ("write".into(), vec![], vec![], true),
            ("a".into(), vec![], vec!["write".into()], false),
            ("b".into(), vec![], vec!["write".into()], false),
        ],
        vec![1, 2, 0],
    );
    let done = HashSet::from(["a".into(), "b".into()]);
    let routes = HashMap::from([("a".into(), Some("write".into()))]);
    assert_eq!(
        plan.ready(done.clone(), HashSet::new(), routes),
        (Some("write"), vec![], true)
    );
    assert_eq!(
        plan.failure("a", true, done, HashSet::new()),
        (false, vec!["write"])
    );
}

#[test]
fn checkpoint_propagation_preserves_executed_and_conditional_children() {
    let graph = WorkflowSchedule::new(
        vec![
            ("d".into(), vec!["c".into()], vec![], false),
            ("c".into(), vec!["b".into()], vec![], false),
            ("b".into(), vec!["a".into()], vec![], false),
            ("a".into(), vec![], vec!["e".into()], false),
            ("e".into(), vec![], vec![], false),
        ],
        vec![3, 2, 1, 0, 4],
    );
    let blocked = HashSet::from(["a".into()]);
    let (_, pending) = graph.unfinished(HashSet::from(["c".into()]), blocked.clone());
    assert_eq!(pending, ["d", "e"]);
    assert_eq!(graph.unfinished(HashSet::new(), blocked).1, ["e"]);
}
