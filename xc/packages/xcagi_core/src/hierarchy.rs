//! Preserve historical leaves for evidence and budgets. A terminal child
//! alone never verifies the active branch.
use pyo3::{
    exceptions::{PyKeyError, PyValueError},
    prelude::*,
};
use std::collections::{HashMap, HashSet};
type Links = HashMap<String, String>;
type Paths = HashMap<String, Vec<String>>;
const BLOCKED: [&str; 5] = ["blocked", "unknown", "failed", "cancelled", "rejected"];
const OPEN: [&str; 7] = [
    "claimed",
    "submitted",
    "running",
    "failed",
    "cancelled",
    "rejected",
    "blocked",
];
type Facts = (bool, bool, bool, Option<String>, bool, bool);
const CYCLE: (&str, &str) = ("hierarchy_cycle", "所有目标必须归属于同一原始目标");
const REPAIR: (&str, &str) = ("hierarchy_replacement_cycle", "替代关系不能形成循环");

fn chain(key: &str, links: &Links, cycle: (&'static str, &'static str)) -> PyResult<Vec<String>> {
    let mut path = vec![];
    let mut current = key;
    while let Some(next) = links.get(current) {
        if path.len() == links.len() {
            return Err(PyValueError::new_err(cycle));
        }
        path.push(next.clone());
        current = next;
    }
    Ok(path)
}

#[pyclass(frozen, get_all, module = "xcagi_core")]
pub struct GoalTree {
    children: Paths,
    ancestors: Paths,
    leaves: Paths,
    sources: Paths,
    resolved: Links,
}

#[pymethods]
impl GoalTree {
    #[new]
    fn new(root: &str, ids: Vec<String>, mut parents: Links, repairs: Links) -> PyResult<Self> {
        parents.remove(root);
        let mut children: Paths = ids.iter().map(|k| (k.clone(), vec![])).collect();
        let mut leaves = children.clone();
        for k in &ids {
            if k == root {
                continue;
            }
            let Some(siblings) = parents
                .get(k)
                .filter(|p| *p != k)
                .and_then(|p| children.get_mut(p))
            else {
                return Err(PyValueError::new_err((
                    "hierarchy_parent_invalid",
                    "目标归属引用不存在或引用自身",
                )));
            };
            siblings.push(k.clone());
        }
        let mut sources = Paths::new();
        let mut resolved = Links::new();
        let mut previous = Links::new();
        for (k, v) in &repairs {
            previous.insert(v.clone(), k.clone());
            let target = chain(k, &repairs, REPAIR)?
                .pop()
                .unwrap_or_else(|| v.clone());
            resolved.insert(k.clone(), target);
        }
        for k in previous.keys() {
            let mut path = chain(k, &previous, REPAIR)?;
            path.reverse();
            sources.insert(k.clone(), path);
        }
        let mut ancestors = Paths::new();
        for k in ids {
            let path = chain(&k, &parents, CYCLE)?;
            if children[&k].is_empty() {
                for p in path.iter().chain([&k]) {
                    if let Some(list) = leaves.get_mut(p) {
                        list.push(k.clone());
                    }
                }
            }
            ancestors.insert(k, path);
        }
        Ok(Self {
            children,
            ancestors,
            leaves,
            sources,
            resolved,
        })
    }
    fn project(&self, mut facts: Vec<(String, Facts)>) -> PyResult<Vec<(String, &'static str)>> {
        facts.sort_by_key(|(k, _)| std::cmp::Reverse(self.ancestors.get(k).map(Vec::len)));
        let mut states = HashMap::new();
        let mut out = Vec::with_capacity(facts.len());
        for (k, (blocked, composite, capable, state, consistent, valid)) in facts {
            let children = self
                .children
                .get(&k)
                .ok_or_else(|| PyKeyError::new_err(k.clone()))?;
            let value = if blocked {
                "blocked"
            } else if !children.is_empty() {
                let active: HashSet<_> = children
                    .iter()
                    .filter(|c| !self.resolved.contains_key(*c))
                    .map(|c| states.get(c).copied().unwrap_or("unknown"))
                    .collect();
                match (active.contains("verified"), active.len()) {
                    (true, 1) => "verified",
                    _ if BLOCKED.iter().any(|s| active.contains(s)) => "blocked",
                    (true, _) => "running",
                    _ if active.contains("running") => "running",
                    _ => "pending",
                }
            } else if composite {
                "unexpanded"
            } else if !capable {
                "blocked"
            } else if !consistent {
                "unknown"
            } else {
                match state.as_deref() {
                    None => "pending",
                    Some("completed") if valid => "verified",
                    Some("completed") => "blocked",
                    Some(s) => OPEN.into_iter().find(|k| *k == s).unwrap_or("unknown"),
                }
            };
            states.insert(k.clone(), value);
            out.push((k, value));
        }
        Ok(out)
    }
}
