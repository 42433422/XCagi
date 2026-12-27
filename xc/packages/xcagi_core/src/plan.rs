//! Ordered workflow scheduling. Match graphlib's discovery order for diagnostics.
#[cfg(feature = "python")]
use pyo3::{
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
        let order = layers(&self.edges, self.waiting);
        if order.len() == self.edges.len() {
            Ok(order)
        } else {
            Err(cycle(&self.edges, self.discovery))
        }
    }
}

/// Kahn traversal. Each ready layer is sorted by the original declaration index.
fn layers(edges: &[Vec<usize>], mut waiting: Vec<usize>) -> Vec<usize> {
    let mut order: Vec<_> = (0..waiting.len()).filter(|&i| waiting[i] == 0).collect();
    let mut start = 0;
    while start < order.len() {
        order[start..].sort_unstable();
        let end = order.len();
        for i in start..end {
            for &child in &edges[order[i]] {
                waiting[child] -= 1;
                if waiting[child] == 0 {
                    order.push(child);
                }
            }
        }
        start = end;
    }
    order
}

/// Iterative DFS like CPython 3.12 graphlib. Start at the first *discovered* node,
/// even if it was introduced as a predecessor before its own declaration.
fn cycle(edges: &[Vec<usize>], discovery: Vec<usize>) -> Vec<usize> {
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
                stack.pop();
                continue;
            };
            if active[next] {
                let mut path: Vec<_> = stack
                    .iter()
                    .map(|&(i, _)| i)
                    .skip_while(|&i| i != next)
                    .collect();
                path.push(next);
                return path;
            }
            if !seen[next] {
                stack.push((next, edges[next].iter()));
            }
        }
    }
    unreachable!("unfinished topological layer without cycle")
}

#[cfg(feature = "python")]
#[pyfunction]
fn plan_order(nodes: &Bound<'_, PyAny>) -> PyResult<(Vec<usize>, Option<String>)> {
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
    let invalid = |msg| Ok((Vec::new(), Some(msg)));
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
    for (i, parents) in incoming.into_iter().enumerate() {
        graph.discovery.push(i);
        for parent in parents.iter() {
            graph.depend(i, positions.as_any().get_item(parent)?.extract()?);
        }
    }
    let route = match graph.order() {
        Ok(order) => return Ok((order, None)),
        Err(path) => path.iter().map(|&i| &ids[i]).collect::<Vec<_>>(),
    };
    let path = PyString::new(py, " -> ").call_method1("join", (route,))?;
    invalid(format!("计划依赖或条件边形成环: {path}"))
}

/// Plan identity and node ID are checked by the owning repository. Compare
/// the four mutable call fields without JSON coercion or a second parameter copy.
#[cfg(feature = "python")]
#[pyfunction]
fn same_planned_call(node: &Bound<'_, PyAny>, step: &Bound<'_, PyAny>) -> PyResult<bool> {
    let py = node.py();
    for key in [
        intern!(py, "tool_id"),
        intern!(py, "action"),
        intern!(py, "params"),
        intern!(py, "depends_on"),
    ] {
        let (a, b) = (node.getattr(key)?, step.getattr(key)?);
        if !a.is(&b) && !a.eq(b)? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Dependencies have already been scoped by the host. Return None on a
/// missing edge or cycle. Callers retain their own rejection codes.
#[cfg(feature = "python")]
#[pyfunction]
fn dependency_order<'py>(nodes: &Bound<'py, PyDict>) -> PyResult<Option<Vec<Bound<'py, PyAny>>>> {
    let ids: Vec<_> = nodes.keys().iter().collect();
    let positions = PyDict::new(nodes.py());
    for (i, key) in ids.iter().enumerate() {
        positions.set_item(key, i)?;
    }
    let mut graph = PlanGraph::new(ids.len());
    for (i, (_, deps)) in nodes.iter().enumerate() {
        for dep in deps.try_iter()? {
            let Some(parent) = positions.get_item(dep?)? else {
                return Ok(None);
            };
            graph.depend(i, parent.extract()?);
        }
    }
    Ok(graph
        .order()
        .ok()
        .map(|order| order.into_iter().map(|i| ids[i].clone()).collect()))
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dependency_order, m)?)?;
    m.add_function(wrap_pyfunction!(same_planned_call, m)?)?;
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
