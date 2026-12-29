//! Codex's update_plan is a checklist. XCAGI must additionally bind proposed
//! work to existing failures, data edges, conditional routes and frozen goals.
//! Compile once per snapshot. Never reuse a graph after a transaction boundary.
use crate::{
    migration::{revision_coverage, revision_dependencies},
    schedule::WorkflowSchedule,
};
use indexmap::IndexSet;
use std::collections::{HashMap, HashSet};

type Names = HashSet<String>;
type Dependencies = HashMap<String, Vec<String>>;
type Links = Vec<(String, String)>;
type Node = (String, Vec<String>, Vec<String>, Links);
type Facts = (String, Vec<String>, Vec<String>, Vec<String>, String, bool);
type Groups = Vec<(String, Vec<String>)>;
type Report = (Vec<String>, Vec<String>, Vec<String>, Links, bool);
type Rejection = (&'static str, &'static str);

#[cfg_attr(feature = "python", pyo3::pyclass(frozen))]
pub struct RevisionGraph {
    active: Names,
    schedule: WorkflowSchedule,
    implicit: Links,
    unknown: bool,
    changed: Names,
    downstream: Links,
    incoming: Names,
}

impl RevisionGraph {
    pub fn compile<E>(
        nodes: Vec<Node>,
        order: Vec<usize>,
        facts: impl FnOnce() -> Result<Vec<Facts>, E>,
        changed: Names,
        reject: impl Fn(&'static str, String) -> E,
    ) -> Result<Self, E> {
        let active: Names = nodes.iter().map(|n| n.0.clone()).collect();
        if changed.is_empty() || !changed.is_subset(&active) {
            return Err(reject(
                "unknown_failure_node",
                "Failure nodes must belong to the active plan".into(),
            ));
        }
        if order.len() != nodes.len() || order.iter().any(|&i| i >= nodes.len()) {
            return Err(reject("invalid_plan", "Invalid traversal order".into()));
        }
        let mut edges = vec![];
        let mut downstream = vec![];
        let mut incoming = Names::new();
        for (id, deps, targets, refs) in &nodes {
            incoming.extend(targets.iter().cloned());
            for (source, path) in refs {
                if !active.contains(source) {
                    return Err(reject(
                        "invalid_reference",
                        format!("Unknown input source: {source}"),
                    ));
                }
                if !deps.contains(source) {
                    edges.push((source.clone(), id.clone()));
                }
                if !changed.contains(id) && changed.contains(source) {
                    downstream.push((source.clone(), path.clone()));
                }
            }
        }
        // Keep the original rejection order. Malformed contracts must not hide
        // the missing failed node or an unbound input at an earlier stage.
        let facts = facts()?;
        let unknown = facts.len() != active.len() || facts.iter().any(|f| !f.5);
        let implicit = revision_dependencies(
            facts
                .into_iter()
                .map(|(id, r, w, l, g, _)| (id, r, w, l, g))
                .collect(),
            edges,
        );
        let mut extra = Dependencies::new();
        for (source, target) in &implicit {
            extra
                .entry(target.clone())
                .or_default()
                .push(source.clone());
        }
        let rows = nodes
            .into_iter()
            .map(|(id, mut deps, targets, _)| {
                if let Some(inputs) = extra.remove(&id) {
                    deps.extend(inputs);
                }
                (id, deps, targets, false)
            })
            .collect();
        Ok(Self {
            active,
            schedule: WorkflowSchedule::new(rows, order),
            implicit,
            unknown,
            changed,
            downstream,
            incoming,
        })
    }

    pub fn report(&self) -> Report {
        fn sorted(ids: Names) -> Vec<String> {
            let mut v: Vec<_> = ids.into_iter().collect();
            v.sort_unstable();
            v
        }
        let (roots, affected) = self.schedule.impact(self.changed.clone());
        let independent = self.active.difference(&affected).cloned().collect();
        (
            sorted(roots),
            sorted(affected),
            sorted(independent),
            self.implicit.clone(),
            self.unknown,
        )
    }
    pub fn downstream_links(&self) -> &Links {
        &self.downstream
    }
    pub fn scope(&self, steps: Vec<(String, String)>) -> Result<(), Rejection> {
        let failed: Names = steps
            .iter()
            .filter(|(id, s)| s == "failed" && self.active.contains(id))
            .map(|(id, _)| id.clone())
            .collect();
        if failed != self.changed
            && (failed.is_disjoint(&self.changed)
                || !self.changed.is_subset(&self.schedule.impact(failed).1))
        {
            return Err((
                "unrelated_replacement",
                "Revision must replace a failed node and remain inside its affected subgraph",
            ));
        }
        let affected = self.schedule.impact(self.changed.clone()).1;
        // Historical steps may share a node. Only its current state can be reused.
        if steps
            .into_iter()
            .collect::<HashMap<_, _>>()
            .iter()
            .any(|(id, status)| {
                !self.changed.contains(id)
                    && affected.contains(id)
                    && matches!(status.as_str(), "completed" | "running")
            })
        {
            return Err((
                "affected_result_requires_reverification",
                "Changed inputs invalidate downstream result reuse",
            ));
        }
        Ok(())
    }

    pub fn remap(&self, deps: &mut Dependencies, outputs: &HashMap<String, String>) {
        deps.retain(|id, _| !self.changed.contains(id));
        for values in deps.values_mut() {
            let unique: IndexSet<_> = values
                .drain(..)
                .map(|id| outputs.get(&id).cloned().unwrap_or(id))
                .collect();
            values.extend(unique);
        }
    }
    pub fn wire(
        &self,
        group: &[String],
        old: &str,
        source: &str,
        original: &[String],
        deps: &mut Dependencies,
    ) -> Result<String, Rejection> {
        if group.iter().any(|id| !deps.contains_key(id)) {
            return Err(("invalid_replacement", "Invalid dependency projection"));
        }
        let members: HashSet<_> = group.iter().collect();
        let roots: Vec<_> = group
            .iter()
            .filter(|id| !deps[*id].iter().any(|p| members.contains(p)))
            .collect();
        let Some(&entry) = roots.first() else {
            return Err(("invalid_replacement", "Replacement has no entry node"));
        };
        if self.incoming.contains(old) && roots.len() != 1 {
            return Err((
                "ambiguous_branch_entry",
                "Conditional replacement needs one entry node",
            ));
        }
        for root in roots {
            deps.get_mut(root)
                .expect("validated member")
                .extend_from_slice(original);
        }
        let local = group
            .iter()
            .map(|id| (id.clone(), deps[id].clone()))
            .collect();
        if !revision_coverage(source.to_owned(), local) {
            return Err((
                "uncovered_replacement_output",
                "Output source must depend on every replacement task",
            ));
        }
        Ok(entry.clone())
    }
}

pub fn validate_groups(
    active: &Names,
    history: &Names,
    groups: &Groups,
    nodes: Vec<String>,
    contracts: Names,
    outputs: Names,
    routes: bool,
) -> Result<(), Rejection> {
    let changed: Names = groups.iter().map(|(id, _)| id.clone()).collect();
    if changed.is_empty() || !changed.is_subset(active) {
        return Err((
            "invalid_replacement",
            "Replaced nodes must belong to the active plan",
        ));
    }
    let count = nodes.len();
    let ids: Names = nodes.into_iter().collect();
    if ids.len() != count || !ids.is_disjoint(active) || !ids.is_disjoint(history) {
        return Err((
            "node_identity_reused",
            "New node identities must never reuse an executed or active identity",
        ));
    }
    let mut unassigned = ids.clone();
    if groups
        .iter()
        .any(|(_, group)| group.is_empty() || group.iter().any(|id| !unassigned.remove(id)))
        || !unassigned.is_empty()
    {
        return Err((
            "invalid_replacement",
            "Every new node must belong to exactly one replacement",
        ));
    }
    if contracts != ids || outputs != changed {
        return Err((
            "missing_contract",
            "Each replacement needs output and acceptance contracts",
        ));
    }
    if routes {
        return Err((
            "routing_contract_changed",
            "Revisions preserve original routing; new conditional coverage needs independent approval",
        ));
    }
    Ok(())
}

#[cfg(feature = "python")]
pub(crate) use host::register;
#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::prelude::*;
    type Obj<'a> = Bound<'a, PyAny>;
    fn admit<T>(result: Result<T, Rejection>, error: &Obj<'_>) -> PyResult<T> {
        match result {
            Ok(x) => Ok(x),
            Err(detail) => Err(PyErr::from_value(error.call1(detail)?)),
        }
    }
    #[pyfunction]
    fn revision_graph(
        nodes: Vec<Node>,
        order: Vec<usize>,
        facts: &Obj<'_>,
        changed: Names,
        error: &Obj<'_>,
    ) -> PyResult<RevisionGraph> {
        RevisionGraph::compile(
            nodes,
            order,
            || facts.call0()?.extract(),
            changed,
            |code, message| match error.call1((code, message)) {
                Ok(value) => PyErr::from_value(value),
                Err(err) => err,
            },
        )
    }
    #[pyfunction]
    fn revision_groups(
        existing: (Names, Names),
        groups: Groups,
        nodes: Vec<String>,
        contracts: Names,
        outputs: Names,
        routes: bool,
        error: &Obj<'_>,
    ) -> PyResult<()> {
        admit(
            validate_groups(
                &existing.0,
                &existing.1,
                &groups,
                nodes,
                contracts,
                outputs,
                routes,
            ),
            error,
        )
    }
    #[pymethods]
    impl RevisionGraph {
        fn impact(&self) -> Report {
            self.report()
        }
        fn require_scope(&self, steps: Vec<(String, String)>, error: &Obj<'_>) -> PyResult<()> {
            admit(self.scope(steps), error)
        }
        fn downstream(&self) -> Links {
            self.downstream_links().clone()
        }
        fn connect(
            &self,
            groups: Groups,
            mut deps: Dependencies,
            outputs: HashMap<String, String>,
            check: &Obj<'_>,
            error: &Obj<'_>,
        ) -> PyResult<(HashMap<String, String>, Dependencies)> {
            let mut entries = HashMap::new();
            for (old, group) in groups {
                let Some(source) = outputs.get(&old).filter(|s| group.contains(s)) else {
                    return admit(
                        Err((
                            "invalid_output_source",
                            "Output source must belong to the replacement",
                        )),
                        error,
                    );
                };
                if !deps.contains_key(&old) {
                    return admit(
                        Err(("invalid_replacement", "Invalid dependency projection")),
                        error,
                    );
                }
                check.call1((&old, &group, source))?;
                let prior = deps[&old].clone();
                let entry = admit(self.wire(&group, &old, source, &prior, &mut deps), error)?;
                entries.insert(old, entry);
            }
            self.remap(&mut deps, &outputs);
            Ok((entries, deps))
        }
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(revision_graph, m)?)?;
        m.add_function(wrap_pyfunction!(revision_groups, m)?)?;
        Ok(())
    }
}

#[test]
fn replacing_one_route_invalidates_reads_but_preserves_the_alternate_path() {
    let graph = RevisionGraph::compile(
        vec![
            ("a".into(), vec![], vec!["c".into()], vec![]),
            ("b".into(), vec![], vec!["c".into()], vec![]),
            ("c".into(), vec![], vec![], vec![]),
            (
                "d".into(),
                vec![],
                vec![],
                vec![("a".into(), ".total".into())],
            ),
        ],
        vec![0, 1, 3, 2],
        || Ok(vec![]),
        Names::from(["a".into()]),
        |code, message| (code, message),
    )
    .unwrap();
    assert_eq!(graph.report().1, ["a", "d"]);
    let mut steps = vec![
        ("a".into(), "failed".into()),
        ("c".into(), "completed".into()),
    ];
    assert_eq!(graph.scope(steps.clone()), Ok(()));
    steps.push(("d".into(), "running".into()));
    assert_eq!(
        graph.scope(steps).unwrap_err().0,
        "affected_result_requires_reverification"
    );
}
