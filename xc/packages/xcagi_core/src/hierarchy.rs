//! Preserve historical leaves for evidence and budgets. A terminal child
//! alone never verifies the active branch.
#[cfg(feature = "python")]
use crate::verification::Row;
#[cfg(feature = "python")]
use pyo3::{
    exceptions::{PyKeyError, PyValueError},
    prelude::*,
    types::{PyDict, PyList, PySet},
};
use std::collections::{HashMap, HashSet};
pub type Links = HashMap<String, String>;
type ProposedNode = (String, String, Option<(String, String)>);
type Revision = (HashSet<String>, HashSet<String>, Links);
pub type Paths = HashMap<String, Vec<String>>;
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
pub type States = Vec<(String, &'static str)>;
pub type Facts = (bool, bool, bool, Option<String>, bool, bool);
const CYCLE: (&str, &str) = ("hierarchy_cycle", "所有目标必须归属于同一原始目标");
const REPAIR: (&str, &str) = ("hierarchy_replacement_cycle", "替代关系不能形成循环");

#[derive(Debug, PartialEq)]
pub enum Error {
    Invalid((&'static str, &'static str)),
    Missing(String),
}

#[cfg(feature = "python")]
impl From<Error> for PyErr {
    fn from(e: Error) -> Self {
        match e {
            Error::Invalid(code) => PyValueError::new_err(code),
            Error::Missing(key) => PyKeyError::new_err(key),
        }
    }
}

fn chain(
    key: &str,
    links: &Links,
    cycle: (&'static str, &'static str),
) -> Result<Vec<String>, Error> {
    let mut path = vec![];
    let mut current = key;
    while let Some(next) = links.get(current) {
        if path.len() == links.len() {
            return Err(Error::Invalid(cycle));
        }
        path.push(next.clone());
        current = next;
    }
    Ok(path)
}

#[cfg_attr(feature = "python", pyclass(frozen, get_all, module = "xcagi_core"))]
pub struct GoalTree {
    pub children: Paths,
    pub ancestors: Paths,
    pub leaves: Paths,
    pub sources: Paths,
    pub resolved: Links,
}

impl GoalTree {
    pub fn new(
        root: &str,
        ids: Vec<String>,
        mut parents: Links,
        repairs: Links,
    ) -> Result<Self, Error> {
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
                return Err(Error::Invalid((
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
    #[cfg(feature = "python")]
    fn visit_dependencies<'a>(
        &'a self,
        key: &str,
        edges: &Bound<'_, PyAny>,
        mut record: impl FnMut(&'a str, &'a str) -> PyResult<()>,
    ) -> PyResult<Option<&'static str>> {
        if edges.py().get_type::<PySet>().call1((edges,))?.len()? != edges.len()? {
            return Ok(Some("执行依赖不能重复"));
        }
        let parents = self
            .ancestors
            .get(key)
            .ok_or_else(|| PyKeyError::new_err(key.to_owned()))?;
        let missing = Some("执行依赖不存在、引用自身或引用祖先");
        for edge in edges.try_iter()? {
            let edge = edge?;
            let Ok(id) = edge.extract::<&str>() else {
                return Ok(missing);
            };
            let Some(path) = self.ancestors.get(id) else {
                return Ok(missing);
            };
            if id == key || parents.iter().any(|p| p == id) {
                return Ok(missing);
            }
            if path.iter().any(|p| p == key) {
                return Ok(Some("父目标不能依赖其内部尚未完成的目标"));
            }
            for leaf in &self.leaves[key] {
                for other in &self.leaves[id] {
                    record(leaf, self.resolved.get(other).unwrap_or(other))?;
                }
            }
        }
        Ok(None)
    }
    /// Each leaf gets one bit in topological order. A dependency contributes
    /// its own bit and all its predecessors. MAX_NODES bounds the tree at 128
    /// non-root nodes; replacement sources still occupy their original slots.
    pub fn schedule<E: From<Error>>(
        &self,
        order: &[String],
        mut dependencies: impl FnMut(&str, &mut dyn FnMut(&str) -> Result<(), Error>) -> Result<(), E>,
        mut resources: impl FnMut(
            &str,
            bool,
            Option<&mut dyn FnMut(String) -> Result<(), Error>>,
        ) -> Result<bool, E>,
    ) -> Result<GoalSchedule, E> {
        if order.len() > u128::BITS as usize {
            return Err(
                Error::Invalid(("hierarchy_node_limit", "目标树节点数量无效或已达到上限")).into(),
            );
        }
        let mut closure: HashMap<&str, u128> = HashMap::with_capacity(order.len());
        let mut last_user = HashMap::new();
        let mut active = HashMap::with_capacity(order.len());
        for (i, key) in order.iter().enumerate() {
            let bit = 1u128 << i;
            let mut upstream = 0;
            dependencies(key, &mut |id| {
                upstream |= *closure
                    .get(id)
                    .ok_or_else(|| Error::Missing(id.to_owned()))?;
                Ok(())
            })?;
            closure.insert(key.as_str(), upstream | bit);
            let parents = self
                .ancestors
                .get(key)
                .ok_or_else(|| Error::Missing(key.clone()))?;
            let mut blocked = false;
            let mut reserve = |resource| {
                if last_user
                    .insert(resource, bit)
                    .is_some_and(|last| last & (upstream | bit) == 0)
                {
                    return Err(Error::Invalid((
                        "hierarchy_resource_conflict",
                        "独占资源冲突的原子目标必须有明确执行依赖",
                    )));
                }
                Ok(())
            };
            for id in parents.iter().chain([key]) {
                let visit = !self.resolved.contains_key(key);
                let flag = resources(id, id != key, visit.then_some(&mut reserve))?;
                blocked |= id != key && flag;
            }
            if !blocked {
                active.insert(key.clone(), (bit, upstream));
            }
        }
        Ok(GoalSchedule(active))
    }
    pub fn project(&self, mut facts: Vec<(String, Facts)>) -> Result<States, Error> {
        facts.sort_by_key(|(k, _)| std::cmp::Reverse(self.ancestors.get(k).map(Vec::len)));
        let mut states = HashMap::new();
        let mut out = Vec::with_capacity(facts.len());
        for (k, (blocked, composite, capable, state, consistent, valid)) in facts {
            let children = self
                .children
                .get(&k)
                .ok_or_else(|| Error::Missing(k.clone()))?;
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

#[cfg_attr(feature = "python", pyclass(frozen))]
pub struct GoalSchedule(HashMap<String, (u128, u128)>);

impl GoalSchedule {
    pub fn evaluate(
        &self,
        tree: &GoalTree,
        facts: Vec<(String, Facts)>,
    ) -> Result<(Vec<String>, States), Error> {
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

#[cfg_attr(feature = "python", pymethods)]
impl GoalTree {
    /// Codex live_thread_spawn_descendants, bounded by this validated tree.
    /// An employee append must also preserve the dependencies of unissued work.
    pub fn revision_scope(
        &self,
        mut stack: Vec<String>,
        started: Vec<String>,
        append: bool,
    ) -> Option<(HashSet<String>, HashSet<String>)> {
        if append {
            return Some((HashSet::new(), self.ancestors.keys().cloned().collect()));
        }
        let mut protected = HashSet::new();
        for id in started {
            if let Some(path) = self.ancestors.get(&id) {
                protected.extend(path.iter().cloned());
                protected.insert(id);
            }
        }
        let mut removed = HashSet::new();
        while let Some(id) = stack.pop() {
            if protected.contains(&id) {
                return None;
            }
            if removed.insert(id.clone()) {
                stack.extend(self.children.get(&id)?.iter().cloned());
            }
        }
        Some((removed, protected))
    }
    /// Only change direct children of the original parent. The reverse repair
    /// index also binds inherited budgets, resources and delegation rights.
    pub fn revision_patch(
        &self,
        parent: &str,
        proposed: Vec<ProposedNode>,
        repairs: Links,
        started: Vec<String>,
        append: bool,
    ) -> Result<Revision, Error> {
        let siblings = self
            .children
            .get(parent)
            .ok_or_else(|| Error::Missing(parent.into()))?;
        let incoming: HashSet<_> = proposed.iter().map(|(id, _, _)| id).collect();
        if incoming.is_empty() {
            return Err(Error::Invalid((
                "hierarchy_coverage_gap",
                "不能用空分解删除尚需完成的父目标",
            )));
        }
        if incoming.len() != proposed.len() {
            return Err(Error::Invalid((
                "hierarchy_node_duplicate",
                "子目标标识不能重复",
            )));
        }
        let mut sources = Links::with_capacity(repairs.len());
        for (source, target) in repairs {
            if !siblings.contains(&source)
                || self.resolved.contains_key(&source)
                || !incoming.contains(&source)
                || self.children.contains_key(&target)
                || !incoming.contains(&target)
                || sources.insert(target, source).is_some()
            {
                return Err(Error::Invalid((
                    "hierarchy_replacement_invalid",
                    "只能为未替代的原同层目标增加唯一新目标",
                )));
            }
        }
        let mut reused = false;
        for id in &incoming {
            if self.children.contains_key(*id) {
                if !siblings.contains(id) {
                    return Err(Error::Invalid((
                        "hierarchy_identity_conflict",
                        "不能移动已有目标、引用父目标或重用其他分支标识",
                    )));
                }
                reused = true;
            }
        }
        if append && (siblings.is_empty() || !sources.is_empty() || reused || proposed.iter().any(|(_, kind, call)| {
            kind != "atomic" || !matches!(call, Some((tool, action)) if tool == "employee" && action == "execute")
        })) {
            return Err(Error::Invalid(("hierarchy_append_invalid", "仅可向已有分解追加新的员工执行节点")));
        }
        let omitted = siblings
            .iter()
            .filter(|id| !incoming.contains(*id))
            .cloned()
            .collect();
        self.revision_scope(omitted, started, append)
            .map(|(removed, protected)| (removed, protected, sources))
            .ok_or(Error::Invalid((
                "hierarchy_started_node",
                "已提交业务的目标及其祖先不能删除",
            )))
    }

    #[cfg(feature = "python")]
    #[new]
    fn py_new(root: &str, ids: Vec<String>, parents: Links, repairs: Links) -> PyResult<Self> {
        Ok(Self::new(root, ids, parents, repairs)?)
    }
    /// Codex live_thread_spawn_descendants indexes descendants once. The
    /// original leaves keep their evidence, but only replacement targets run.
    pub fn active_leaves(&self, root: &str) -> Result<Vec<String>, Error> {
        let mut ids = self
            .leaves
            .get(root)
            .ok_or_else(|| Error::Missing(root.into()))?
            .clone();
        ids.retain(|id| !self.resolved.contains_key(id));
        ids.sort_unstable();
        Ok(ids)
    }
    #[cfg(feature = "python")]
    fn expand_dependencies(
        &self,
        key: &str,
        edges: &Bound<'_, PyAny>,
        graph: &Row<'_>,
    ) -> PyResult<Option<&'static str>> {
        self.visit_dependencies(key, edges, |leaf, dep| {
            graph
                .as_any()
                .get_item(leaf)?
                .cast_into::<PySet>()?
                .add(dep)
        })
    }

    /// Resolve every stored ancestor before releasing a descendant, as in
    /// Codex control/resume. Expand composites only once into the shared DAG.
    #[cfg(feature = "python")]
    fn execution_schedule<'py>(
        &self,
        nodes: &Row<'py>,
        edges: &Bound<'py, PyAny>,
        root: &str,
    ) -> PyResult<(Row<'py>, GoalSchedule)> {
        use indexmap::IndexMap;
        use std::collections::BTreeSet;
        let leaves = self
            .leaves
            .get(root)
            .ok_or_else(|| PyKeyError::new_err(root.to_owned()))?;
        let mut deps: IndexMap<&str, BTreeSet<&str>> = leaves
            .iter()
            .map(String::as_str)
            .filter(|&id| id != root)
            .map(|id| (id, BTreeSet::new()))
            .collect();
        // Consume lazily so the first invalid edge precedes later scope errors.
        for item in edges.try_iter()? {
            let (key, links): (String, Bound<'_, PyAny>) = item?.extract()?;
            if let Some(issue) = self.visit_dependencies(&key, &links, |leaf, dep| {
                deps.get_mut(leaf)
                    .ok_or_else(|| PyKeyError::new_err(leaf.to_owned()))?
                    .insert(dep);
                Ok(())
            })? {
                return Err(PyValueError::new_err((
                    "hierarchy_dependency_invalid",
                    issue,
                )));
            }
        }
        let cycle = || PyValueError::new_err(("hierarchy_dependency_cycle", "执行依赖形成循环"));
        let mut graph = crate::plan::PlanGraph::new(deps.len());
        for (i, links) in deps.values().enumerate() {
            for &dep in links {
                graph.depend(i, deps.get_index_of(dep).ok_or_else(cycle)?);
            }
        }
        let order: Vec<_> = graph
            .order()
            .map_err(|_| cycle())?
            .into_iter()
            .map(|i| {
                deps.get_index(i)
                    .map(|(id, _)| id.to_string())
                    .ok_or_else(cycle)
            })
            .collect::<PyResult<_>>()?;
        let schedule = self.schedule(
            &order,
            |key, add| {
                for dep in &deps[key] {
                    add(dep)?;
                }
                Ok(())
            },
            |k, parent, reserve| resources(nodes, k, parent, reserve),
        )?;
        let frozen = PyDict::new(nodes.py());
        for (id, links) in deps {
            frozen.set_item(id, PyList::new(nodes.py(), links)?)?;
        }
        Ok((frozen, schedule))
    }
    #[cfg(feature = "python")]
    #[pyo3(name = "schedule")]
    fn py_schedule(
        &self,
        order: Vec<String>,
        deps: &Row<'_>,
        nodes: &Row<'_>,
    ) -> PyResult<GoalSchedule> {
        self.schedule(
            &order,
            |k, add| {
                for dep in deps.as_any().get_item(k)?.try_iter()? {
                    add(dep?.extract()?)?;
                }
                Ok(())
            },
            |k, parent, reserve| resources(nodes, k, parent, reserve),
        )
    }
    #[cfg(feature = "python")]
    #[pyo3(name = "project")]
    fn py_project(&self, facts: Vec<(String, Facts)>) -> PyResult<States> {
        Ok(self.project(facts)?)
    }
}

#[cfg(feature = "python")]
fn resources(
    nodes: &Row<'_>,
    k: &str,
    parent: bool,
    reserve: Option<&mut dyn FnMut(String) -> Result<(), Error>>,
) -> PyResult<bool> {
    let node = nodes.as_any().get_item(k)?;
    let blocked = parent && node.get_item("blocked_on")?.is_truthy()?;
    if let Some(reserve) = reserve {
        for resource in node.get_item("exclusive_resources")?.try_iter()? {
            reserve(resource?.extract()?)?;
        }
    }
    Ok(blocked)
}

#[cfg(feature = "python")]
fn consistent<'py>(aliases: &Row<'py>, call: &Bound<'py, PyAny>) -> PyResult<bool> {
    use crate::context::{Meter, View};
    let mut receipt = call.field("receipt")?;
    if aliases.len() == 1 && receipt.is_exact_instance_of::<PyDict>() {
        return Ok(call.field("hierarchy_plan_version")?.integer());
    }
    if !receipt.is_truthy()? {
        receipt = PyDict::new(call.py()).into_any();
    }
    // Compare each alias with the same call. Preserve custom Mod getters.
    let fields = [
        "state",
        "child_run_id",
        "tool_id",
        "action",
        "hierarchy_plan_version",
    ];
    let expected = fields
        .map(|field| call.field(field))
        .into_iter()
        .collect::<PyResult<Vec<_>>>()?;
    let flag = |v: &Bound<'py, PyAny>, key| {
        if v.is_exact_instance_of::<PyDict>() {
            v.field(key)
        } else {
            v.call_method1("get", (key,))
        }
    };
    for (_, item) in aliases {
        let evidence = item.field("receipt")?;
        if !evidence.eq(&receipt)? {
            return Ok(false);
        }
        for (field, value) in fields.into_iter().zip(&expected) {
            let candidate = item.field(field)?;
            if !candidate.eq(value)? || (field == "hierarchy_plan_version" && !candidate.integer())
            {
                return Ok(false);
            }
        }
        // Equality would allow True to stand in for version 1 and vice versa.
        for field in ["success", "verified"] {
            if !flag(&evidence, field)?.is(&flag(&receipt, field)?) {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pymethods]
impl GoalSchedule {
    // Like Codex notify_parent_of_terminal_turn, bind the child to its original
    // parent. A terminal event alone cannot release dependent business actions.
    fn evaluate_calls(
        &self,
        tree: &GoalTree,
        plan: &Row<'_>,
        by_goal: &Row<'_>,
        preview: bool,
    ) -> PyResult<(Vec<String>, States, Paths)> {
        use crate::context::View;
        let mut tasks = Paths::new();
        let mut facts = Vec::new();
        if preview || !by_goal.is_empty() {
            let nodes = plan.as_any().get_item("nodes")?.cast_into::<PyDict>()?;
            facts.reserve(nodes.len());
            for (key, node) in nodes {
                let id = key.extract::<String>()?;
                let cap = node.get_item("capability")?;
                let blocked = node.get_item("blocked_on")?.is_truthy()?;
                let composite = node.get_item("kind")?.eq("composite")?;
                let mut fact = (blocked, composite, cap.is_truthy()?, None, true, false);
                if let Some(group) = by_goal.get_item(&key)? {
                    let aliases = group.cast::<PyDict>()?;
                    let distinct = PyDict::new(key.py());
                    for (_, item) in aliases {
                        distinct.set_item(
                            (item.field("child_task_id")?, item.field("fingerprint")?),
                            item,
                        )?;
                    }
                    if preview {
                        let ids = tasks.entry(id.clone()).or_default();
                        for (identity, _) in &distinct {
                            ids.push(identity.get_item(0)?.str()?.extract()?);
                        }
                    }
                    if let Some((_, call)) = distinct.iter().next().filter(|_| !blocked && fact.2) {
                        fact.4 = consistent(aliases, &call)?;
                        fact.5 = distinct.len() == 1
                            && fact.4
                            && crate::subtasks::hierarchy_bound_receipt(
                                &call,
                                &cap,
                                plan.as_any().get_item("version")?,
                                false,
                            )?;
                        let value = call.field("state")?;
                        fact.3 = Some(if value.is_string() {
                            value.extract()?
                        } else {
                            String::new()
                        });
                    }
                }
                facts.push((id, fact));
            }
        }
        let (eligible, states) = self.evaluate(tree, facts)?;
        Ok((eligible, states, tasks))
    }
    #[pyo3(name = "evaluate")]
    fn py_evaluate(
        &self,
        tree: &GoalTree,
        facts: Vec<(String, Facts)>,
    ) -> PyResult<(Vec<String>, States)> {
        Ok(self.evaluate(tree, facts)?)
    }
}

#[cfg(feature = "python")]
#[pyfunction]
fn hierarchy_evidence<'py>(
    nodes: &Row<'py>,
    rows: &Bound<'py, PyAny>,
) -> PyResult<HashMap<String, Bound<'py, PySet>>> {
    use std::collections::hash_map::Entry;
    let mut groups = HashMap::new();
    for row in rows.try_iter()? {
        let row = row?;
        let key = dict_field!(row.cast::<PyDict>()?, "goal_node_id");
        if let Ok(id) = key.extract::<&str>() {
            if nodes.contains(id)? {
                let ids = match groups.entry(id.to_owned()) {
                    Entry::Occupied(e) => e.into_mut(),
                    Entry::Vacant(e) => e.insert(PySet::empty(nodes.py())?),
                };
                ids.add(row.get_item("child_run_id")?)?;
            }
        }
    }
    Ok(groups)
}

#[cfg(feature = "python")]
#[pyfunction]
fn hierarchy_goal_ids<'py>(
    nodes: &Row<'py>,
    active: bool,
) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyList>)> {
    let pending = PyList::empty(nodes.py());
    let completed = PyList::empty(nodes.py());
    // Dispatch needs the current leaves. Review must retain superseded failures.
    for (id, node) in nodes {
        let row = node.cast::<PyDict>()?;
        let state = if active {
            node.get_item(pyo3::intern!(nodes.py(), "state"))?
        } else {
            dict_field!(row, "state")
        };
        if state.eq(pyo3::intern!(nodes.py(), "verified"))? {
            completed.append(id)?;
        } else if !dict_field!(row, "child_node_ids").is_truthy()?
            && (!active || !dict_field!(row, "replacement_node_id").is_truthy()?)
        {
            pending.append(id)?;
        }
    }
    Ok((pending, completed))
}

#[cfg(feature = "python")]
native_functions!(pub register; hierarchy_evidence, hierarchy_goal_ids);

#[test]
fn cycle_and_unverified_leaves_do_not_pass() {
    let ids = vec!["root".to_string(), "x".to_string(), "y".to_string()];
    let parents = Links::from([("x".into(), "y".into()), ("y".into(), "x".into())]);
    assert!(matches!(
        GoalTree::new("root", ids.clone(), parents, Links::new()),
        Err(Error::Invalid(CYCLE))
    ));
    let tree = GoalTree::new(
        "root",
        ids,
        Links::from([("x".into(), "root".into()), ("y".into(), "root".into())]),
        Links::new(),
    )
    .unwrap();
    let state = (
        false,
        false,
        true,
        Some("completed".to_string()),
        true,
        false,
    );
    assert_eq!(
        tree.project(vec![("x".into(), state)]).unwrap()[0].1,
        "blocked"
    );
    let conflict = tree.schedule::<Error>(
        &["x".into(), "y".into()],
        |_, _| Ok(()),
        |_, _, visit| {
            visit.unwrap()("printer".into())?;
            Ok(false)
        },
    );
    assert!(matches!(
        conflict,
        Err(Error::Invalid(("hierarchy_resource_conflict", _)))
    ));
}
