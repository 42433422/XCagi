//! Use the same consume-once adjacency walk as Codex live_thread_spawn_descendants.
//! The host supplies validated plan identities and keeps the SQL activation fence.
use crate::manifest::{propagate, Edges};
use crate::verification::{child, flag, nonempty, text, Row};
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyDict, PyInt, PyList, PySet},
};
use std::collections::{BTreeMap, BTreeSet, HashMap};

type Impact = (Vec<String>, Vec<String>, BTreeMap<String, Option<String>>);

#[pyfunction]
fn migration_impact(
    old: &Row<'_>,
    new: &Row<'_>,
    before: &Row<'_>,
    after: &Row<'_>,
) -> PyResult<Impact> {
    let (mut parents, mut children, mut consumers) = (Edges::new(), Edges::new(), Edges::new());
    let mut affected = BTreeSet::new();
    let mut mapping = BTreeMap::new();
    for (id, node) in old.iter() {
        let key = id.extract::<String>()?;
        let current = new.get_item(&id)?;
        if match &current {
            Some(other) => node.ne(other)?,
            None => true,
        } {
            affected.insert(key.clone());
        }
        mapping.insert(key.clone(), current.map(|_| key));
    }
    for (id, _) in new.iter() {
        if !old.contains(&id)? {
            affected.insert(id.extract()?);
        }
    }
    let exists =
        |key: &Bound<'_, PyAny>| -> PyResult<bool> { Ok(old.contains(key)? || new.contains(key)?) };
    let dependencies_changed = before.ne(after)?;
    let unchanged = affected.is_empty() && !dependencies_changed;
    for (tree, original) in [(old, true), (new, false)] {
        for (id, node) in tree.iter() {
            // Shared nodes need just one set of edges.
            if !original && !affected.contains(id.extract::<&str>()?) {
                continue;
            }
            let parent = dict_field!(node.cast::<PyDict>()?, "parent_node_id");
            if exists(&parent)? && !unchanged {
                let (parent, key) = (parent.extract::<String>()?, id.extract::<String>()?);
                children
                    .entry(parent.clone())
                    .or_default()
                    .push(key.clone());
                parents.entry(key).or_default().push(parent);
            }
        }
    }
    // Added and removed nodes are already seeds. Every further discovery
    // is a shared node, bounded by the host's original node limit.
    propagate(children, &mut affected);
    let need_consumers = !unchanged && mapping.keys().any(|id| !affected.contains(id));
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
                affected.insert(id.to_owned());
            }
            for value in values {
                let source = value.extract::<&str>().map_err(|_| invalid())?;
                if !exists(&value)? {
                    return Err(invalid());
                }
                if !need_consumers {
                    continue;
                }
                consumers
                    .entry(source.to_owned())
                    .or_default()
                    .push(id.to_owned());
            }
        }
        if !dependencies_changed {
            break;
        }
    }
    // A removed dependency still invalidates its consumer. Aggregate parents
    // are invalidated last and cannot accidentally freeze an unaffected sibling.
    propagate(consumers, &mut affected);
    propagate(parents, &mut affected);
    let inherited = mapping
        .keys()
        .filter(|id| !affected.contains(*id))
        .cloned()
        .collect();
    Ok((affected.into_iter().collect(), inherited, mapping))
}

#[pyfunction]
fn migration_repair_sources<'py>(
    rows: &Bound<'py, PyAny>,
    proved_absent: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PySet>> {
    let mut repairs = HashMap::<String, Vec<Row<'py>>>::new();
    for row in rows.try_iter()? {
        let row = row?.cast_into::<PyDict>()?;
        let sources = dict_field!(&row, "repair_source_node_ids");
        if let Ok(ids) = sources.cast::<PyList>() {
            for id in ids {
                if let Ok(key) = id.extract::<String>() {
                    repairs.entry(key).or_default().push(row.clone());
                }
            }
        }
    }
    let sources = PySet::empty(rows.py())?;
    for row in rows.try_iter()? {
        let row = row?.cast_into::<PyDict>()?;
        let Some(receipt) = child(&row, "receipt")? else {
            continue;
        };
        let version = dict_field!(&row, "hierarchy_plan_version");
        if !nonempty(&row, &["child_run_id", "goal_node_id", "child_task_id"])?
            || !version.is_exact_instance_of::<PyInt>()
            || version.lt(1)?
            || !text(&row, "state", "failed")?
            || !text(&receipt, "status", "failed")?
            || !flag(&receipt, "success", false)?
            || flag(&receipt, "verified", true)?
            || !flag(&receipt, "definitive_failure", true)?
            || dict_field!(&receipt, "artifacts").is_truthy()?
        {
            continue;
        }
        let child = dict_field!(&row, "child_run_id");
        if !dict_field!(&receipt, "run_id").eq(&child)?
            || !dict_field!(&receipt, "task_id").eq(dict_field!(&row, "child_task_id"))?
            || !proved_absent.call1((receipt,))?.is_truthy()?
        {
            continue;
        }
        let node = dict_field!(&row, "goal_node_id");
        let Some(targets) = repairs.get(node.extract::<&str>()?) else {
            continue;
        };
        for target in targets {
            let replacement = dict_field!(target, "goal_node_id");
            let next = dict_field!(target, "child_run_id");
            let revision = dict_field!(target, "hierarchy_plan_version");
            if !replacement.is_none()
                && !replacement.eq("")?
                && !replacement.eq(&node)?
                && !next.is_none()
                && !next.eq("")?
                && !next.eq(&child)?
                && revision.is_exact_instance_of::<PyInt>()
                && revision.gt(&version)?
            {
                sources.add(&child)?;
                break;
            }
        }
    }
    Ok(sources)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(migration_impact, m)?)?;
    m.add_function(wrap_pyfunction!(migration_repair_sources, m)?)
}
