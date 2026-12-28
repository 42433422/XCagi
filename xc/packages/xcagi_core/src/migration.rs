//! Use the same consume-once adjacency walk as Codex live_thread_spawn_descendants.
//! The host supplies validated plan identities and keeps the SQL activation fence.
use crate::manifest::{propagate, Edges};
use crate::{context::Meter, outcomes::Receipt, plan::Record};
use std::collections::{BTreeMap, BTreeSet, HashMap};
pub type Impact = (Vec<String>, Vec<String>, BTreeMap<String, Option<String>>);

/// Observe both revisions before walking descendants. A removed dependency
/// still invalidates consumers. Parents are visited last to spare siblings.
#[derive(Default)]
pub struct Revision {
    parents: Edges,
    children: Edges,
    consumers: Edges,
    affected: BTreeSet<String>,
    mapping: BTreeMap<String, Option<String>>,
}
impl Revision {
    pub fn original(&mut self, key: String, retained: bool, changed: bool) {
        if !retained || changed {
            self.affected.insert(key.clone());
        }
        self.mapping.insert(key.clone(), retained.then_some(key));
    }
    pub fn added(&mut self, id: String) {
        self.affected.insert(id);
    }
    pub fn parent(&mut self, key: String, parent: String) {
        self.children
            .entry(parent.clone())
            .or_default()
            .push(key.clone());
        self.parents.entry(key).or_default().push(parent);
    }
    pub fn descendants(&mut self) -> bool {
        propagate(std::mem::take(&mut self.children), &mut self.affected);
        self.mapping.keys().any(|id| !self.affected.contains(id))
    }
    pub fn dependencies_changed(&mut self, key: &str) {
        self.affected.insert(key.to_owned());
    }
    pub fn consumer(&mut self, source: &str, id: &str) {
        self.consumers
            .entry(source.to_owned())
            .or_default()
            .push(id.to_owned());
    }
    pub fn finish(mut self) -> Impact {
        propagate(self.consumers, &mut self.affected);
        propagate(self.parents, &mut self.affected);
        let inherited = self
            .mapping
            .keys()
            .filter(|id| !self.affected.contains(*id))
            .cloned()
            .collect();
        (self.affected.into_iter().collect(), inherited, self.mapping)
    }
}

pub trait RepairRow: Meter + Receipt + Record {
    fn node_id(&self) -> Result<&str, Self::Error>;
}
impl RepairRow for &serde_json::Value {
    fn node_id(&self) -> Result<&str, Self::Error> {
        Ok(self.as_str().unwrap_or_default())
    }
}

/// A repair is admissible only after original-effect absence was proved
/// and a strictly newer plan assigned a different child and node.
pub fn repairs<R: RepairRow, I: IntoIterator<Item = Result<R, R::Error>>>(
    mut rows: impl FnMut() -> Result<I, R::Error>,
    absent: impl Fn(&R) -> Result<bool, R::Error>,
    mut emit: impl FnMut(R) -> Result<(), R::Error>,
) -> Result<(), R::Error> {
    let mut repairs = HashMap::<String, Vec<R>>::new();
    for row in rows()? {
        let row = row?;
        if row.dictionary()? {
            row.field("repair_source_node_ids")?.any(|id| {
                if let Some(key) = id.string() {
                    repairs.entry(key.to_owned()).or_default().push(row.clone());
                }
                Ok(false)
            })?;
        }
    }
    for row in rows()? {
        let row = row?;
        if !row.dictionary()? {
            continue;
        }
        let receipt = row.field("receipt")?;
        if !receipt.is_object() {
            continue;
        }
        let child = row.field("child_run_id")?;
        let node = row.field("goal_node_id")?;
        let task = row.field("child_task_id")?;
        let Some(version) = row.field("hierarchy_plan_version")?.count(1)? else {
            continue;
        };
        if [&child, &node, &task]
            .into_iter()
            .any(|s| !s.is_string() || s.string() == Some(""))
            || row.field("state")?.string() != Some("failed")
            || receipt.field("status")?.string() != Some("failed")
            || !receipt.no("success")?
            || receipt.yes("verified")?
            || !receipt.yes("definitive_failure")?
            || receipt.marked("artifacts")?
            || !receipt.field("run_id")?.same(&child)?
            || !receipt.field("task_id")?.same(&task)?
            || !absent(&receipt)?
        {
            continue;
        }
        let Some(targets) = repairs.get(node.node_id()?) else {
            continue;
        };
        for target in targets {
            let replacement = target.field("goal_node_id")?;
            let next = target.field("child_run_id")?;
            if !replacement.is_null()
                && !replacement.equals("")?
                && !replacement.same(&node)?
                && !next.is_null()
                && !next.equals("")?
                && !next.same(&child)?
            {
                if let Some(revision) = target.field("hierarchy_plan_version")?.count(1)? {
                    if R::compare(&revision, &version)?.is_gt() {
                        emit(child)?;
                        break;
                    }
                }
            }
        }
    }
    Ok(())
}

// Contracts are scoped to the current plan. Only compare nodes sharing a
// resource. Writers block readers, but a failed reader never blocks a writer.
type Contract = (String, Vec<String>, Vec<String>, Vec<String>, String);
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn revision_dependencies(
    contracts: Vec<Contract>,
    references: Vec<(String, String)>,
) -> Vec<(String, String)> {
    let mut implicit: BTreeSet<_> = references.into_iter().collect();
    let mut consumers = HashMap::<_, Vec<_>>::new();
    for (id, reads, writes, locks, group) in &contracts {
        for key in reads.iter().chain(writes) {
            consumers.entry((0, key)).or_default().push(id);
        }
        for key in locks {
            consumers.entry((1, key)).or_default().push(id);
        }
        if !group.is_empty() {
            consumers.entry((2, group)).or_default().push(id);
        }
    }
    for (id, _, writes, locks, group) in &contracts {
        let affected = writes
            .iter()
            .map(|v| (0, v))
            .chain(locks.iter().map(|v| (1, v)))
            .chain((!group.is_empty()).then_some((2, group)));
        for key in affected {
            for &target in &consumers[&key] {
                if id != target {
                    implicit.insert((id.clone(), target.clone()));
                }
            }
        }
    }
    implicit.into_iter().collect()
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn revision_coverage(source: String, mut predecessors: Edges) -> bool {
    let group: BTreeSet<_> = predecessors.keys().cloned().collect();
    for deps in predecessors.values_mut() {
        deps.retain(|id| group.contains(id));
    }
    let mut seen = BTreeSet::from([source]);
    propagate(predecessors, &mut seen);
    seen == group
}

/// Only active steps participate. Unlike a workflow route, every explicit
/// prerequisite is required. A cycle of failed steps has no unique root.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn revision_roots(steps: Vec<(String, Vec<String>, bool)>) -> Vec<String> {
    let names: indexmap::IndexSet<_> = steps.iter().map(|(id, _, _)| id.as_str()).collect();
    let mut failed = BTreeSet::new();
    let mut edges = vec![Vec::new(); names.len()];
    for (id, deps, failure) in &steps {
        if *failure {
            failed.insert(id.as_str());
        }
        edges[names.get_index_of(id.as_str()).unwrap()].extend(
            deps.iter()
                .filter_map(|dep| names.get_index_of(dep.as_str())),
        );
    }
    failed
        .iter()
        .filter(|&&id| {
            let mut root = true;
            crate::plan::walk(&edges, names.get_index_of(id), false, |start, i| {
                if i != start && failed.contains(names[i]) {
                    root = false;
                }
            });
            root
        })
        .map(|id| (*id).to_owned())
        .collect()
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{Impact, Revision};
    use crate::verification::Row;
    use pyo3::{
        exceptions::PyValueError,
        prelude::*,
        types::{PyDict, PyList, PySet},
    };
    impl super::RepairRow for Bound<'_, PyAny> {
        fn node_id(&self) -> PyResult<&str> {
            self.extract()
        }
    }
    #[pyfunction]
    fn migration_impact(
        old: &Row<'_>,
        new: &Row<'_>,
        before: &Row<'_>,
        after: &Row<'_>,
    ) -> PyResult<Impact> {
        let mut impact = Revision::default();
        for (id, node) in old.iter() {
            let key = id.extract()?;
            let current = new.get_item(&id)?;
            let changed = match &current {
                Some(other) => node.ne(other)?,
                None => false,
            };
            impact.original(key, current.is_some(), changed);
        }
        for (id, _) in new.iter() {
            if !old.contains(&id)? {
                impact.added(id.extract()?);
            }
        }
        let exists = |key: &Bound<'_, PyAny>| -> PyResult<bool> {
            Ok(old.contains(key)? || new.contains(key)?)
        };
        let dependencies_changed = before.ne(after)?;
        let unchanged = impact.affected.is_empty() && !dependencies_changed;
        for (tree, original) in [(old, true), (new, false)] {
            for (id, node) in tree.iter() {
                // Shared nodes need just one set of edges.
                if !original && !impact.affected.contains(id.extract::<&str>()?) {
                    continue;
                }
                let parent = dict_field!(node.cast::<PyDict>()?, "parent_node_id");
                if exists(&parent)? && !unchanged {
                    let (parent, key) = (parent.extract::<String>()?, id.extract::<String>()?);
                    impact.parent(key, parent);
                }
            }
        }
        let need_consumers = impact.descendants() && !unchanged;
        let invalid = || PyValueError::new_err("迁移计划存在无效依赖引用");
        for (source, other) in [(before, after), (after, before)] {
            for (key, refs) in source.iter() {
                let id = key.extract::<&str>().map_err(|_| invalid())?;
                let values = refs.cast::<PyList>().map_err(|_| invalid())?;
                if !exists(&key)? {
                    return Err(invalid());
                }
                if dependencies_changed
                    && match other.get_item(&key)? {
                        Some(original) => refs.ne(original)?,
                        None => !values.is_empty(),
                    }
                {
                    impact.dependencies_changed(id);
                }
                for value in values {
                    let source = value.extract::<&str>().map_err(|_| invalid())?;
                    if !exists(&value)? {
                        return Err(invalid());
                    }
                    if !need_consumers {
                        continue;
                    }
                    impact.consumer(source, id);
                }
            }
            if !dependencies_changed {
                break;
            }
        }
        Ok(impact.finish())
    }
    #[pyfunction]
    fn migration_repair_sources<'py>(
        rows: &Bound<'py, PyAny>,
        proved_absent: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PySet>> {
        let sources = PySet::empty(rows.py())?;
        super::repairs(
            || rows.try_iter(),
            |receipt| proved_absent.call1((receipt,))?.is_truthy(),
            |child| sources.add(child),
        )?;
        Ok(sources)
    }
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(super::revision_dependencies, m)?)?;
        m.add_function(wrap_pyfunction!(super::revision_coverage, m)?)?;
        m.add_function(wrap_pyfunction!(super::revision_roots, m)?)?;
        m.add_function(wrap_pyfunction!(migration_impact, m)?)?;
        m.add_function(wrap_pyfunction!(migration_repair_sources, m)?)
    }
}
#[test]
fn removed_child_invalidates_parent_but_not_sibling() {
    let mut revision = Revision::default();
    for key in ["parent", "removed", "sibling", "consumer"] {
        revision.original(key.into(), key != "removed", false);
    }
    revision.parent("removed".into(), "parent".into());
    revision.parent("sibling".into(), "parent".into());
    revision.descendants();
    revision.consumer("removed", "consumer");
    let (affected, inherited, _) = revision.finish();
    assert_eq!(affected, ["consumer", "parent", "removed"]);
    assert_eq!(inherited, ["sibling"]);
}

#[test]
fn revision_roots_cross_successes_but_not_unrelated_branches() {
    let roots = revision_roots(vec![
        ("leaf".into(), vec!["mid".into()], true),
        ("mid".into(), vec!["root".into()], false),
        ("root".into(), vec![], true),
        ("other".into(), vec![], true),
    ]);
    assert_eq!(roots, ["other", "root"]);
    let facts = vec![
        (
            "a".into(),
            vec![],
            vec!["file".into()],
            vec![],
            String::new(),
        ),
        (
            "b".into(),
            vec!["file".into()],
            vec![],
            vec![],
            String::new(),
        ),
        (
            "c".into(),
            vec![],
            vec![],
            vec!["file".into()],
            "file".into(),
        ),
    ];
    assert_eq!(
        revision_dependencies(facts, vec![]),
        [("a".into(), "b".into())]
    );
}
