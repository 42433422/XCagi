//! Ordered workflow scheduling. Match graphlib's discovery order for diagnostics.
#[cfg(feature = "python")]
mod approval;
pub mod attempt;
pub mod clarification;
pub mod preflight;
pub mod revision;
pub mod revision_execution;
pub mod revision_storage;
#[cfg(feature = "python")]
use crate::verification::{child, Row};
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyDict, PySet, PyString},
};

/// Dense declaration indices. Each dependency is a data or control edge.
pub struct PlanGraph {
    edges: Vec<Vec<usize>>,
    waiting: Vec<usize>,
    discovery: Vec<usize>,
}

impl PlanGraph {
    pub fn new(nodes: usize) -> Self {
        Self {
            edges: vec![Vec::new(); nodes],
            waiting: vec![0; nodes],
            discovery: Vec::with_capacity(nodes),
        }
    }

    pub fn depend(&mut self, node: usize, parent: usize) {
        self.edges[parent].push(node);
        self.waiting[node] += 1;
        self.discovery.push(parent);
    }

    pub fn order(self) -> Result<Vec<usize>, Vec<usize>> {
        self.traverse(None).map(|(order, _)| order)
    }

    /// Kahn traversal. Plans use declaration order within each layer. Mods
    /// activate by configured priority and authorize in graphlib FIFO order.
    fn traverse(mut self, activation: Option<bool>) -> Result<(Vec<usize>, usize), Vec<usize>> {
        use std::{cmp::Reverse, collections::BinaryHeap};
        let mut ready = BinaryHeap::new();
        let mut order = Vec::with_capacity(self.edges.len());
        let mut serial = 0;
        let mut enqueue = |depth, id| {
            serial += 1;
            Reverse(match activation {
                None => (depth, id, id),
                Some(true) => (0, id, id),
                Some(false) => (0, serial, id),
            })
        };
        if activation == Some(false) {
            let mut seen = vec![false; self.edges.len()];
            for &id in &self.discovery {
                if self.waiting[id] == 0 && !seen[id] {
                    ready.push(enqueue(0, id));
                    seen[id] = true;
                }
            }
        } else {
            for (id, &n) in self.waiting.iter().enumerate() {
                if n == 0 {
                    ready.push(enqueue(0, id));
                }
            }
        }
        let mut layers = 0;
        while let Some(Reverse((depth, _, id))) = ready.pop() {
            layers = depth + 1;
            order.push(id);
            for &child in &self.edges[id] {
                self.waiting[child] -= 1;
                if self.waiting[child] == 0 {
                    ready.push(enqueue(depth + 1, child));
                }
            }
        }
        if activation == Some(true) || order.len() == self.edges.len() {
            Ok((order, layers))
        } else {
            Err(walk(&self.edges, self.discovery, true, |_, _| {})
                .expect("unfinished topological layer without cycle"))
        }
    }
}

/// Iterative DFS like CPython 3.12 graphlib. Start at the first *discovered* node,
/// even if it was introduced as a predecessor before its own declaration.
/// Diagnostics stop on a back edge. Employee graphs also need postorder,
/// including cyclic components, with the root of each traversal tree.
pub(crate) fn walk(
    edges: &[Vec<usize>],
    discovery: impl IntoIterator<Item = usize>,
    stop_on_cycle: bool,
    mut finish: impl FnMut(usize, usize),
) -> Option<Vec<usize>> {
    let mut seen = vec![false; edges.len()];
    let mut active = vec![false; edges.len()];
    let mut stack = Vec::new();
    for root in discovery {
        if seen[root] {
            continue;
        }
        stack.push((root, edges[root].iter()));
        while let Some((v, children)) = stack.last_mut() {
            active[*v] = true;
            seen[*v] = true;
            let Some(&next) = children.next() else {
                active[*v] = false;
                finish(root, *v);
                stack.pop();
                continue;
            };
            if stop_on_cycle && active[next] {
                let mut path: Vec<_> = stack
                    .iter()
                    .map(|&(i, _)| i)
                    .skip_while(|&i| i != next)
                    .collect();
                path.push(next);
                return Some(path);
            }
            if !seen[next] {
                stack.push((next, edges[next].iter()));
            }
        }
    }
    None
}

#[cfg(feature = "python")]
#[pyfunction]
fn plan_order(nodes: &Bound<'_, PyAny>) -> PyResult<(Vec<usize>, Option<String>)> {
    let (order, error, _, _) = plan_profile(nodes, None)?;
    Ok((order, error))
}

#[cfg(feature = "python")]
#[pyfunction(signature = (nodes, parents=None))]
fn plan_profile(
    nodes: &Bound<'_, PyAny>,
    parents: Option<&Bound<'_, PyDict>>,
) -> PyResult<(Vec<usize>, Option<String>, usize, usize)> {
    let py = nodes.py();
    let nodes = nodes.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    let ids = nodes
        .iter()
        .map(|node| node.getattr(intern!(py, "node_id")))
        .collect::<PyResult<Vec<_>>>()?;
    let positions = PyDict::new(py);
    let mut incoming = Vec::with_capacity(nodes.len());
    for (i, id) in ids.iter().enumerate() {
        positions.set_item(id, i)?;
        incoming.push(PySet::empty(py)?);
    }
    let invalid = |msg| Ok((Vec::new(), Some(msg), 0, 0));
    if positions.len() != nodes.len() {
        return invalid("node_id 不能重复".to_owned());
    }
    for (i, node) in nodes.iter().enumerate() {
        let id = &ids[i];
        if !id.is_truthy()? {
            return invalid("存在空 node_id".to_owned());
        }
        if !node.getattr(intern!(py, "tool_id"))?.is_truthy()? {
            return invalid(format!("节点 {id} 缺少 tool_id"));
        }
        if !node.getattr(intern!(py, "action"))?.is_truthy()? {
            return invalid(format!("节点 {id} 缺少 action"));
        }
        for dep in node.getattr(intern!(py, "depends_on"))?.try_iter()? {
            let dep = dep?;
            if !positions.contains(&dep)? {
                return invalid(format!("节点 {id} 依赖不存在: {dep}"));
            }
            if dep.eq(id)? {
                return invalid(format!("节点 {id} 不能依赖自身"));
            }
            incoming[i].add(dep)?;
        }
    }
    // Validate all data edges first, then default and conditional routes.
    for (id, node) in ids.iter().zip(&nodes) {
        let default = node.getattr(intern!(py, "next"))?;
        let branches = node.getattr(intern!(py, "branches"))?;
        let targets = branches
            .try_iter()?
            .map(|b| PyResult::Ok(("branch", b?.getattr(intern!(py, "target"))?)));
        for edge in std::iter::once(Ok(("next", default))).chain(targets) {
            let (kind, target): (&str, Bound<'_, PyAny>) = edge?;
            if kind == "next" && target.is_none() {
                continue;
            }
            if kind == "branch" && !target.is_truthy()? {
                return invalid(format!("节点 {id} 的 branch 缺少 target"));
            }
            let Some(index) = positions.get_item(&target)? else {
                return invalid(format!("节点 {id} 的 {kind} 目标不存在: {target}"));
            };
            if id.eq(&target)? {
                return invalid(format!("节点 {id} 的 {kind} 不能指向自身"));
            }
            incoming[index.extract::<usize>()?].add(id)?;
        }
    }
    let mut graph = PlanGraph::new(nodes.len());
    for (i, parents) in incoming.iter().enumerate() {
        graph.discovery.push(i);
        for parent in parents.iter() {
            graph.depend(i, positions.as_any().get_item(parent)?.extract()?);
        }
    }
    let edges = graph.waiting.iter().sum();
    let route = match graph.traverse(None) {
        Ok((order, layers)) => {
            // Publish only the validated graph, including conditional edges.
            if let Some(out) = parents {
                for (id, deps) in ids.iter().zip(incoming) {
                    out.set_item(id, deps)?;
                }
            }
            return Ok((order, None, edges, layers));
        }
        Err(path) => path.iter().map(|&i| &ids[i]).collect::<Vec<_>>(),
    };
    let path = PyString::new(py, " -> ").call_method1("join", (route,))?;
    invalid(format!("计划依赖或条件边形成环: {path}"))
}

/// Persisted records are Python model attributes or fields of original JSON.
/// Missing required attributes must never compare equal as two null values.
pub trait Record: crate::context::View {
    fn attribute(&self, key: &'static str) -> Result<Option<Self>, Self::Error>;
    fn dictionary(&self) -> Result<bool, Self::Error> {
        Ok(self.is_object())
    }
    fn different(&self, other: &Self) -> Result<bool, Self::Error> {
        Ok(!self.same(other)?)
    }
    fn matches_id(&self, id: &str) -> Result<bool, Self::Error> {
        Ok(self.string() == Some(id))
    }
    fn identical(&self, other: &Self) -> bool;
}

impl Record for &serde_json::Value {
    fn attribute(&self, key: &'static str) -> Result<Option<Self>, Self::Error> {
        crate::context::View::get(self, key)
    }
    fn identical(&self, other: &Self) -> bool {
        std::ptr::eq(*self, *other)
    }
}

#[cfg(feature = "python")]
impl Record for Bound<'_, PyAny> {
    #[inline(always)]
    fn attribute(&self, key: &'static str) -> PyResult<Option<Self>> {
        macro_rules! fields {
            ($($name:ident)+) => { match key {
                $(stringify!($name)=>self.getattr(intern!(self.py(),stringify!($name))),)+
                _=>self.getattr(key)
            }}
        }
        fields!(step_id node_id action tool_id params depends_on status output risk idempotent
                read_only call_id metadata run_id employee_id message user_id event_type data event_id sequence
                plan_id nodes steps)
        .map(Some)
    }
    fn dictionary(&self) -> PyResult<bool> {
        self.cast::<PyDict>()?;
        Ok(true)
    }
    fn different(&self, other: &Self) -> PyResult<bool> {
        self.ne(other)
    }
    fn matches_id(&self, id: &str) -> PyResult<bool> {
        self.eq(id)
    }
    fn identical(&self, other: &Self) -> bool {
        self.is(other)
    }
}

macro_rules! required {
    ($obj:expr,$key:expr) => {
        match $obj.attribute($key)? {
            Some(value) => value,
            None => return Ok(false),
        }
    };
}
pub(crate) use required;

pub(crate) fn same_fields<R: Record>(
    a: &R,
    b: &R,
    fields: &[&'static str],
) -> Result<bool, R::Error> {
    for &key in fields {
        let (left, right) = (required!(a, key), required!(b, key));
        if !left.identical(&right) && !left.same(&right)? {
            return Ok(false);
        }
    }
    Ok(true)
}

pub fn same_call<R: Record>(node: &R, step: &R) -> Result<bool, R::Error> {
    same_fields(node, step, &["tool_id", "action", "params", "depends_on"])
}

/// Like Codex with_cached_approval, all keys must match. XCAGI also binds
/// the single original ledger step; session renewal is checked separately.
pub fn same_catalog_action<R: Record>(run: &R, original: &R) -> Result<bool, R::Error> {
    fn sole_step<R: Record>(run: &R) -> Result<Option<R>, R::Error> {
        Ok(run.attribute("steps")?.and_then(|steps| {
            steps
                .list()
                .filter(|items| items.len() == 1)
                .and_then(|mut items| items.next())
        }))
    }
    let (Some(step), Some(prior)) = (sole_step(run)?, sole_step(original)?) else {
        return Ok(false);
    };
    Ok(
        same_fields(run, original, &["run_id", "user_id", "created_at"])?
            && same_call(&step, &prior)?
            && same_fields(&step, &prior, &["step_id", "node_id", "risk", "idempotent"])?,
    )
}

#[cfg(feature = "python")]
#[pyfunction]
fn catalog_action_matches<'py>(
    run: &Bound<'py, PyAny>,
    original: &Bound<'py, PyAny>,
) -> PyResult<bool> {
    same_catalog_action(run, original)
}

#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn same_planned_call<'py>(
    node: &Bound<'py, PyAny>,
    step: &Bound<'py, PyAny>,
) -> PyResult<bool> {
    same_call(node, step)
}

/// Index once and require a one-to-one binding. A duplicate persisted step
/// must not hide an earlier receipt when the plan is resumed.
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn plan_bindings<'py>(
    nodes: &Bound<'py, PyAny>,
    steps: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    let py = nodes.py();
    let id = intern!(py, "node_id");
    let index = PyDict::new(py);
    for step in steps.try_iter()? {
        let step = step?;
        let key = step.getattr(id)?;
        if index.contains(&key)? {
            return Ok(None);
        }
        index.set_item(key, step)?;
    }
    let keys = PySet::empty(py)?;
    for node in nodes.try_iter()? {
        let key = node?.getattr(id)?;
        if !index.contains(&key)? || keys.contains(&key)? {
            return Ok(None);
        }
        keys.add(key)?;
    }
    Ok((index.len() == keys.len()).then_some(index))
}

/// Rebuild per snapshot, as in Codex rollout reconstruction. Keep every
/// attempt in ledger order: a later rejection cannot discharge a prior write.
#[cfg(feature = "python")]
#[pyfunction]
fn revision_calls<'py>(
    calls: &Bound<'py, PyAny>,
) -> PyResult<std::collections::HashMap<String, Vec<Bound<'py, PyAny>>>> {
    let mut by_step = std::collections::HashMap::<_, Vec<_>>::new();
    for call in calls.try_iter()? {
        let call = call?;
        let id: String = call.getattr(intern!(calls.py(), "step_id"))?.extract()?;
        by_step.entry(id).or_default().push(call);
    }
    Ok(by_step)
}

pub fn replacement_safe<R: Record>(
    step: &R,
    attempts: &[R],
    unknown: impl Fn(&R) -> Result<bool, R::Error>,
    bound: impl Fn(&R, &R) -> Result<bool, R::Error>,
    rejected: impl Fn(&R) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    if attempts.is_empty() {
        return Ok(!required!(step, "attempt_count").truthy()?
            && !required!(step, "started_at").truthy()?);
    }
    let id = required!(step, "step_id");
    for call in attempts {
        let state = required!(call, "status");
        let output = required!(call, "output");
        let contract = required!(call, "metadata").field("verification_contract")?;
        if !id.same(&required!(call, "step_id"))?
            || state.equals("running")?
            || unknown(&output)?
            || !contract.is_object()
            || !bound(call, &contract)?
            || !(contract.field("read_only")?.is_true()
                || state.equals("failed")? && rejected(&output)?)
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
fn revision_effects_safe<'py>(
    step: &Bound<'py, PyAny>,
    calls: Vec<Bound<'py, PyAny>>,
    unknown: &Bound<'py, PyAny>,
    bound: &Bound<'py, PyAny>,
    rejected: &Bound<'py, PyAny>,
) -> PyResult<bool> {
    replacement_safe(
        step,
        &calls,
        |output| unknown.call1((output,))?.is_truthy(),
        |call, contract| bound.call1((call, contract))?.is_truthy(),
        |output| rejected.call1((output,))?.is_truthy(),
    )
}

/// Resolve the audited node first. A legacy invocation without a matching
/// ID may select only one unfinished call, never the first of several.
#[cfg(feature = "python")]
#[pyfunction]
fn plan_dispatch_step<'py>(
    steps: &Bound<'py, PyDict>,
    node_id: &str,
    tool: &str,
    action: &str,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    if let Some(bound) = steps.get_item(node_id)? {
        return Ok(Some(bound));
    }
    let py = steps.py();
    let mut candidate = None;
    for (_, step) in steps.iter() {
        if step.getattr(intern!(py, "tool_id"))?.eq(tool)?
            && step.getattr(intern!(py, "action"))?.eq(action)?
        {
            let state = step.getattr(intern!(py, "status"))?;
            if !state.eq("completed")? && !state.eq("skipped")? && candidate.replace(step).is_some()
            {
                return Ok(None);
            }
        }
    }
    Ok(candidate)
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature=(metadata, steps=None))]
pub(crate) fn plan_approvals<'py>(
    metadata: &Bound<'py, PyDict>,
    steps: Option<&Bound<'py, PyDict>>,
) -> PyResult<Option<Bound<'py, PySet>>> {
    let ids = PySet::empty(metadata.py())?;
    let values = dict_field!(metadata, "approval_required_node_ids");
    if values.is_truthy()? {
        let Ok(items) = values.cast::<pyo3::types::PyList>() else {
            return Ok(None);
        };
        for item in items.iter() {
            let key = item.str()?;
            if let Some(steps) = steps {
                if !steps.contains(&key)? {
                    return Ok(None);
                }
            }
            ids.add(key)?;
        }
    }
    Ok(Some(ids))
}

pub fn can_replay<R: Record>(step: &R, spec: &R) -> Result<bool, R::Error> {
    Ok(required!(step, "idempotent").truthy()?
        && !spec.is_null()
        && required!(spec, "idempotent").truthy()?
        && required!(spec, "read_only").truthy()?
        && required!(step, "risk").equals("low")?
        && required!(spec, "risk").equals("low")?)
}

/// A verified frontier admits untouched work to its own approval flow. It
/// does not confer a previous step's permission on a retry.
pub fn allowed<R: Record>(
    node: &R,
    step: &R,
    spec: &R,
    needs_approval: impl FnOnce(R) -> Result<bool, R::Error>,
    frontier: bool,
    approved: &str,
    checkpoint: &str,
) -> Result<bool, R::Error> {
    if spec.is_null() {
        return Ok(false);
    }
    let status = required!(step, "status");
    let pending = status.equals("pending")?;
    let grade = required!(step, "risk");
    if frontier
        && pending
        && required!(node, "risk").same(&grade)?
        && grade.same(&required!(spec, "risk"))?
    {
        let frozen = required!(step, "idempotent");
        if required!(node, "idempotent").same(&frozen)?
            && frozen.same(&required!(spec, "idempotent"))?
        {
            return Ok(true);
        }
    }
    if grade.equals("high")? {
        let id = required!(step, "step_id");
        return Ok(
            (!approved.is_empty() && pending && id.matches_id(approved)?)
                || (!checkpoint.is_empty()
                    && (pending || status.equals("running")?)
                    && id.matches_id(checkpoint)?),
        );
    }
    Ok(!needs_approval(required!(node, "node_id"))?
        && (pending || status.equals("running")? || status.equals("failed")?)
        && required!(node, "idempotent").truthy()?
        && required!(node, "risk").same(&grade)?
        && can_replay(step, spec)?)
}
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn can_replay_interrupted_read<'py>(
    step: &Bound<'py, PyAny>,
    spec: &Bound<'py, PyAny>,
) -> PyResult<bool> {
    can_replay(step, spec)
}
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn continuation_allowed<'py>(
    node: &Bound<'py, PyAny>,
    step: &Bound<'py, PyAny>,
    spec: &Bound<'py, PyAny>,
    approvals: &Bound<'py, PySet>,
    frontier: bool,
    approved: &str,
    checkpoint: &str,
) -> PyResult<bool> {
    allowed(
        node,
        step,
        spec,
        |id| approvals.contains(id),
        frontier,
        approved,
        checkpoint,
    )
}

/// Dependencies have already been scoped by the host. Return None on a
/// missing edge or task cycle. Mod activation drains independent components;
/// Mod authorization raises the original CycleError before granting any access.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature=(nodes, *, mod_activation=None))]
fn dependency_order<'py>(
    nodes: &Bound<'py, PyDict>,
    mod_activation: Option<bool>,
) -> PyResult<Option<Vec<Bound<'py, PyAny>>>> {
    let ids: Vec<_> = nodes.keys().iter().collect();
    let positions = PyDict::new(nodes.py());
    for (i, key) in ids.iter().enumerate() {
        positions.set_item(key, i)?;
    }
    let mut graph = PlanGraph::new(ids.len());
    for (i, (_, deps)) in nodes.iter().enumerate() {
        graph.discovery.push(i);
        for dep in deps.try_iter()? {
            let Some(parent) = positions.get_item(dep?)? else {
                return Ok(None);
            };
            graph.depend(i, parent.extract()?);
        }
    }
    let project = |order: Vec<usize>| {
        order
            .into_iter()
            .map(|i| ids[i].clone())
            .collect::<Vec<_>>()
    };
    match graph.traverse(mod_activation) {
        Ok((order, _)) => Ok(Some(project(order))),
        Err(path) if mod_activation.is_some() => {
            let error = nodes.py().import("graphlib")?.getattr("CycleError")?;
            Err(PyErr::from_value(
                error.call1(("nodes are in a cycle", project(path)))?,
            ))
        }
        Err(_) => Ok(None),
    }
}

/// Codex request_user_input binds the answer to an offered choice. XCAGI's
/// displayed IDs may be numeric; always recover the original typed row.
#[cfg(feature = "python")]
#[pyfunction]
fn clarification_target<'py>(
    parameters: &Row<'py>,
    choices: &Bound<'py, PyAny>,
    nested: bool,
    ambiguous: bool,
) -> PyResult<Row<'py>> {
    let invalid = "答案只能指定一个唯一目标 ID";
    let unmatched = "请选择当前问题列出的候选对象，目标范围不能在回答中更换";
    let patch = if nested && parameters.len() == 1 {
        child(parameters, "payload")?.unwrap_or_else(|| parameters.clone())
    } else {
        parameters.clone()
    };
    if patch.len() != 1 || !patch.contains("id")? {
        return Err(PyValueError::new_err(invalid));
    }
    let id = dict_field!(&patch, "id");
    if id.is_none() || id.eq("")? {
        return Err(PyValueError::new_err(if nested {
            "请提供唯一目标 ID"
        } else {
            invalid
        }));
    }
    if !ambiguous && !choices.is_truthy()? {
        return Ok(patch);
    }
    let key = id.str()?;
    let mut selected = None;
    for item in choices.try_iter()? {
        let Ok(row) = item?.cast_into::<PyDict>() else {
            continue;
        };
        let value = dict_field!(&row, "id");
        if value.is_none() || value.eq("")? || !value.str()?.as_any().eq(&key)? {
            continue;
        }
        if selected.replace(row).is_some() {
            return Err(PyValueError::new_err(unmatched));
        }
    }
    selected.ok_or_else(|| PyValueError::new_err(unmatched))
}

#[cfg(feature = "python")]
#[pyfunction]
fn clarification_candidates<'py>(rows: &Bound<'py, PyAny>) -> PyResult<Vec<(usize, Row<'py>)>> {
    let mut result = Vec::new();
    for (index, row) in rows.try_iter()?.take(20).enumerate() {
        let row = row?;
        let entry = PyDict::new(row.py());
        if let Ok(data) = row.cast::<PyDict>() {
            for key in [
                "id",
                "product_id",
                "customer_id",
                "material_id",
                "record_id",
            ] {
                let Some(id) = data.get_item(key)? else {
                    continue;
                };
                if !id.is_none() && !id.eq("")? {
                    entry.set_item("id", id)?;
                    break;
                }
            }
            if entry.is_empty() {
                continue;
            }
            for key in [
                "name",
                "product_name",
                "unit_name",
                "customer_name",
                "material_name",
                "model_number",
            ] {
                let Some(name) = data.get_item(key)? else {
                    continue;
                };
                if !name.is_truthy()? {
                    continue;
                }
                let name = name.str()?.call_method0(intern!(row.py(), "strip"))?;
                if name.is_truthy()? {
                    entry.set_item("name", name)?;
                    break;
                }
            }
        } else if !row.is_none() && !row.eq("")? {
            entry.set_item("id", row)?;
        } else {
            continue;
        }
        result.push((index, entry));
    }
    Ok(result)
}

/// Explicitly scoped operations never gain permissions from displayed fields.
#[cfg(feature = "python")]
#[pyfunction]
fn clarification_fields(
    reason: &str,
    parameters: &Row<'_>,
    fields: &Bound<'_, PyAny>,
    allowed: &Bound<'_, PySet>,
) -> PyResult<Option<&'static str>> {
    if parameters.is_empty() {
        return Ok(None);
    }
    let strict = matches!(
        reason,
        "multi_unit"
            | "report_scope"
            | "reversal_confirm"
            | "inventory_count_diff"
            | "journal_entry_reverse"
            | "batch_scope"
            | "credit_limit_exceed"
    );
    let permitted = PySet::new(allowed.py(), allowed.iter())?;
    if !strict && fields.is_truthy()? {
        for item in fields.try_iter()? {
            if let Ok(row) = item?.cast::<PyDict>() {
                let key = dict_field!(row, "key");
                if key.is_truthy()? {
                    permitted.add(key.str()?)?;
                }
            }
        }
    }
    for (key, _) in parameters.iter() {
        if !permitted.contains(key)? {
            return Ok(Some(if strict {
                "答案包含当前澄清步骤未授权的参数"
            } else {
                "答案参数与当前澄清字段不匹配"
            }));
        }
    }
    Ok(None)
}

/// Checked on both sides of approval against the caller's owned ELT preview.
#[cfg_attr(feature = "python", pyfunction)]
pub fn product_preview_error(
    target: &str,
    status: &str,
    rollback: bool,
    busy: bool,
    counts: (i64, i64, i64),
    valid_only: bool,
) -> Option<&'static str> {
    let (new, updates, invalid) = counts;
    if target != "products"
        || status != "preview_ready"
        || rollback
        || busy
        || updates != 0
        || new == 0
    {
        Some("此产品导入仅接受已就绪的新建行预演，请核对原 ELT 任务")
    } else if invalid != 0 && !valid_only {
        Some("预演包含错误行，必须明确确认仅导入正确行")
    } else {
        None
    }
}

/// As in Codex FunctionCallOutputPayload, tool success is metadata. Acceptance
/// requires both an observed file and a complete count of persisted products.
#[cfg_attr(feature = "python", pyfunction)]
pub fn product_import_verdict(
    qualifying: i64,
    anomalies: i64,
    stored: i64,
    tool_success: bool,
    expected: &str,
    observed: Option<&str>,
) -> (bool, &'static str, bool) {
    let accepted = qualifying >= 0 && qualifying == stored && observed == Some(expected);
    let status = match (accepted, anomalies) {
        (false, _) => "failed",
        (true, 0) => "completed",
        _ => "partial",
    };
    (accepted, status, tool_success && qualifying != stored)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(product_preview_error, m)?)?;
    m.add_function(wrap_pyfunction!(product_import_verdict, m)?)?;
    m.add_function(wrap_pyfunction!(dependency_order, m)?)?;
    m.add_function(wrap_pyfunction!(plan_bindings, m)?)?;
    m.add_function(wrap_pyfunction!(revision_calls, m)?)?;
    m.add_function(wrap_pyfunction!(revision_effects_safe, m)?)?;
    m.add_function(wrap_pyfunction!(plan_dispatch_step, m)?)?;
    m.add_function(wrap_pyfunction!(plan_approvals, m)?)?;
    m.add_function(wrap_pyfunction!(can_replay_interrupted_read, m)?)?;
    m.add_function(wrap_pyfunction!(continuation_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(preflight::python::plan_preflight, m)?)?;
    m.add_function(wrap_pyfunction!(same_planned_call, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_action_matches, m)?)?;
    approval::register(m)?;
    attempt::python::register(m)?;
    revision::register(m)?;
    revision_execution::register(m)?;
    revision_storage::register(m)?;
    clarification::python::register(m)?;
    m.add_function(wrap_pyfunction!(clarification_target, m)?)?;
    m.add_function(wrap_pyfunction!(clarification_candidates, m)?)?;
    m.add_function(wrap_pyfunction!(clarification_fields, m)?)?;
    m.add_function(wrap_pyfunction!(plan_profile, m)?)?;
    m.add_function(wrap_pyfunction!(plan_order, m)?)
}

#[test]
fn layers_and_cycle_work_without_a_host() {
    let mut plan = PlanGraph::new(4);
    plan.depend(1, 2);
    plan.depend(0, 3);
    assert_eq!(plan.order(), Ok(vec![2, 3, 0, 1]));
    let mut plan = PlanGraph::new(2);
    plan.depend(1, 0);
    plan.depend(0, 1);
    assert_eq!(plan.order(), Err(vec![0, 1, 0]));
}
