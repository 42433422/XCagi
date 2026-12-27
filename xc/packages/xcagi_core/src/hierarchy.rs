//! Preserve historical leaves for evidence and budgets. A terminal child
//! alone never verifies the active branch.
use crate::verification::Row;
use pyo3::{
    exceptions::{PyKeyError, PyValueError},
    prelude::*,
    types::{PyDict, PySet},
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
type States = Vec<(String, &'static str)>;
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
    /// Each leaf gets one bit in topological order. A dependency contributes
    /// its own bit and all its predecessors. MAX_NODES bounds the tree at 128
    /// non-root nodes; replacement sources still occupy their original slots.
    fn schedule(
        &self,
        order: Vec<String>,
        deps: &Row<'_>,
        nodes: &Row<'_>,
    ) -> PyResult<GoalSchedule> {
        if order.len() > u128::BITS as usize {
            return Err(PyValueError::new_err((
                "hierarchy_node_limit",
                "目标树节点数量无效或已达到上限",
            )));
        }
        let mut closure: HashMap<&str, u128> = HashMap::with_capacity(order.len());
        let mut last_user = HashMap::new();
        let mut active = HashMap::with_capacity(order.len());
        for (i, key) in order.iter().enumerate() {
            let bit = 1u128 << i;
            let mut upstream = 0;
            for dep in deps.as_any().get_item(key)?.try_iter()? {
                let dep = dep?;
                let id = dep.extract::<&str>()?;
                upstream |= *closure
                    .get(id)
                    .ok_or_else(|| PyKeyError::new_err(id.to_owned()))?;
            }
            closure.insert(key.as_str(), upstream | bit);
            let parents = self
                .ancestors
                .get(key)
                .ok_or_else(|| PyKeyError::new_err(key.clone()))?;
            let mut blocked = false;
            for id in parents.iter().chain([key]) {
                let node = nodes.as_any().get_item(id)?;
                blocked |= id != key && node.get_item("blocked_on")?.is_truthy()?;
                if self.resolved.contains_key(key) {
                    continue;
                }
                for resource in node.get_item("exclusive_resources")?.try_iter()? {
                    let resource = resource?.extract::<String>()?;
                    if last_user
                        .insert(resource, bit)
                        .is_some_and(|last| last & (upstream | bit) == 0)
                    {
                        return Err(PyValueError::new_err((
                            "hierarchy_resource_conflict",
                            "独占资源冲突的原子目标必须有明确执行依赖",
                        )));
                    }
                }
            }
            if !blocked {
                active.insert(key.clone(), (bit, upstream));
            }
        }
        Ok(GoalSchedule(active))
    }
    fn project(&self, mut facts: Vec<(String, Facts)>) -> PyResult<States> {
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

#[pyclass(frozen)]
struct GoalSchedule(HashMap<String, (u128, u128)>);

#[pymethods]
impl GoalSchedule {
    fn evaluate(
        &self,
        tree: &GoalTree,
        facts: Vec<(String, Facts)>,
    ) -> PyResult<(Vec<String>, States)> {
        let states = tree.project(facts)?;
        let mut verified = 0u128;
        for (id, state) in &states {
            if *state == "verified" {
                if let Some((bit, _)) = self.0.get(id) {
                    verified |= bit;
                }
            }
        }
        let eligible = self
            .0
            .iter()
            .filter_map(|(k, (_, prior))| (prior & !verified == 0).then_some(k.clone()))
            .collect();
        Ok((eligible, states))
    }
}

#[pyfunction]
fn hierarchy_evidence<'py>(
    nodes: &Row<'py>,
    rows: &Bound<'py, PyAny>,
) -> PyResult<HashMap<String, Bound<'py, PySet>>> {
    let mut groups = HashMap::new();
    for row in rows.try_iter()? {
        let row = row?;
        let key = dict_field!(row.cast::<PyDict>()?, "goal_node_id");
        if let Ok(id) = key.extract::<&str>() {
            if nodes.contains(id)? {
                let ids = match groups.entry(id.to_owned()) {
                    std::collections::hash_map::Entry::Occupied(e) => e.into_mut(),
                    std::collections::hash_map::Entry::Vacant(e) => {
                        e.insert(PySet::empty(nodes.py())?)
                    }
                };
                ids.add(row.get_item("child_run_id")?)?;
            }
        }
    }
    Ok(groups)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(hierarchy_evidence, m)?)
}
