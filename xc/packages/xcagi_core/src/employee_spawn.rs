//! As in Codex thread_spawn::prepare, a proposal supplies work, not a caller
//! identity. Resolve local names only against the parent's frozen task map.
#[cfg(feature = "python")]
use crate::verification::Row;
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{IntoPyDict, PyDict, PySet, PyString},
};
use regex::Regex;
use std::sync::LazyLock;

// Like Codex agent/control/runtime_context.rs, follow only the request's
// descendants in declaration order. XCAGI duties can share prerequisites or
// reference one another, so we need postorder over a graph rather than a tree.
use crate::plan::walk;
use indexmap::{IndexMap, IndexSet};
use std::collections::HashSet;

type Roles = Vec<(String, Vec<String>)>;
type ContextPlan = (Roles, Option<Vec<Vec<String>>>);

#[cfg_attr(feature = "python", pyclass(frozen))]
pub struct EmployeeGraph {
    names: IndexSet<String>,
    edges: Vec<Vec<usize>>,
}

#[cfg_attr(feature = "python", pymethods)]
impl EmployeeGraph {
    #[cfg(feature = "python")]
    #[new]
    fn compile(rows: Roles, rejected: HashSet<String>) -> Self {
        Self::new(rows, rejected)
    }

    pub fn order(&self, root: &str) -> Vec<String> {
        match self.names.get_index_of(root) {
            Some(id) => self.labels(self.reachable(id)),
            None => vec![root.to_owned()],
        }
    }

    pub fn cycle(&self, root: Option<&str>) -> Option<Vec<String>> {
        let start = match root {
            Some(name) => self.reachable(self.names.get_index_of(name)?),
            None => (0..self.names.len()).collect(),
        };
        walk(&self.edges, start, true, |_, _| {}).map(|path| self.labels(path))
    }

    pub fn context(&self, root: &str) -> ContextPlan {
        let Some(id) = self.names.get_index_of(root) else {
            return (vec![(root.to_owned(), vec![])], None);
        };
        let order = self.reachable(id);
        if walk(&self.edges, order.iter().copied(), true, |_, _| {}).is_none() {
            return (
                order
                    .into_iter()
                    .map(|i| {
                        (
                            self.names[i].clone(),
                            self.labels(self.edges[i].iter().copied()),
                        )
                    })
                    .collect(),
                None,
            );
        }

        // Kosaraju's second pass. A reverse edge from outside this request
        // must never let an unrelated employee join the context.
        let mut reverse = vec![Vec::new(); self.names.len()];
        for &i in &order {
            for &p in &self.edges[i] {
                reverse[p].push(i);
            }
        }
        let mut group = vec![0; self.names.len()];
        walk(&reverse, order.iter().rev().copied(), false, |leader, i| {
            group[i] = leader
        });
        let mut members = vec![Vec::new(); self.names.len()];
        let mut consumers = vec![HashSet::new(); self.names.len()];
        for &i in &order {
            members[group[i]].push(i);
            for &p in &self.edges[i] {
                if group[p] != group[i] {
                    consumers[group[p]].insert(group[i]);
                }
            }
        }
        // Append each prerequisite in execution order, including interleaved groups.
        let mut parents = vec![Vec::new(); self.names.len()];
        for &i in &order {
            for &target in &consumers[group[i]] {
                parents[target].push(self.names[i].clone());
            }
        }
        let rows = order
            .into_iter()
            .map(|i| (self.names[i].clone(), parents[group[i]].clone()))
            .collect();
        let mut shared: Vec<_> = members
            .into_iter()
            .filter(|ids| ids.len() > 1)
            .map(|ids| {
                let mut names = self.labels(ids);
                names.sort_unstable();
                names
            })
            .collect();
        shared.sort_unstable();
        (rows, Some(shared))
    }
}

impl EmployeeGraph {
    pub fn new(rows: Roles, rejected: HashSet<String>) -> Self {
        let rows: IndexMap<_, _> = rows.into_iter().collect();
        let mut names: IndexSet<_> = rows.keys().cloned().collect();
        let mut edges = Vec::with_capacity(rows.len());
        for (id, parents) in rows {
            // A normalized self-reference is still the first admission error.
            let mut deps = Vec::with_capacity(parents.len());
            if rejected.contains(&id) {
                deps.push(edges.len());
            }
            deps.extend(parents.into_iter().map(|p| names.insert_full(p).0));
            edges.push(deps);
        }
        edges.resize_with(names.len(), Vec::new);
        Self { names, edges }
    }

    fn labels(&self, indices: impl IntoIterator<Item = usize>) -> Vec<String> {
        indices.into_iter().map(|i| self.names[i].clone()).collect()
    }

    fn reachable(&self, root: usize) -> Vec<usize> {
        let mut order = Vec::new();
        walk(&self.edges, [root], false, |_, i| order.push(i));
        order
    }
}

const CONTROL: &str = "assignments children chain execute_limit runtime_context permissions
    user_id tenant_id owner_id mod_id active_mod_id task_id run_id agent_run_id step_id node_id
    parent_task_id parent_run_id root_task_id root_run_id contract_digest contract_sha256";

/// Resolve in declared order against the frozen parent map. The first missing
/// dependency rejects the entire proposal before input or reference checks.
pub fn parents<'a, T, E>(
    dependencies: impl IntoIterator<Item = &'a str>,
    resolve: impl FnMut(&str) -> Result<Option<T>, E>,
) -> Result<Option<Vec<T>>, E> {
    dependencies.into_iter().map(resolve).collect()
}

pub fn check_input(name: &str) -> Result<(), &'static str> {
    if name.starts_with('_') || CONTROL.split_ascii_whitespace().any(|field| name == field) {
        return Err("拆分输入不能覆盖执行身份、权限或再次提交拆分");
    }
    Ok(())
}

/// Rewrite only sites already admitted by the plan's reference validator.
pub fn bind_references<E>(
    text: &str,
    mut resolve: impl FnMut(&str) -> Result<String, E>,
) -> Result<String, E> {
    static REFERENCE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\{\{[\s\x1c-\x1f]*(?:(?:node_outputs|outputs|steps|nodes)\.)*([^{}.\[]*)([^{}]*?)[\s\x1c-\x1f]*\}\}").unwrap()
    });
    let mut result = String::with_capacity(text.len());
    let mut start = 0;
    for capture in REFERENCE.captures_iter(text) {
        let span = capture.get(0).unwrap();
        result.push_str(&text[start..span.start() + 2]);
        result.push_str(&resolve(&capture[1])?);
        result.push_str(&capture[2]);
        result.push_str("}}");
        start = span.end();
    }
    result.push_str(&text[start..]);
    Ok(result)
}

// Only the actor and tenant have historically accepted numeric and text
// forms interchangeably. The plan digest serializes *all* fields as text.
#[cfg(feature = "python")]
macro_rules! scope_keys {
    ($row:expr; $($key:ident),+) => { [$(pyo3::intern!($row.py(), stringify!($key))),+] };
}

#[cfg(feature = "python")]
fn identity<'py>(row: &Row<'py>, key: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyString>> {
    if let Some(value) = row.get_item(key)? {
        if value.is_truthy()? {
            return value.str();
        }
    }
    Ok(PyString::new(row.py(), ""))
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_request_scope<'py>(
    employee_id: &Bound<'py, PyAny>,
    task: &Bound<'py, PyAny>,
    context: &Row<'py>,
) -> PyResult<Row<'py>> {
    let scope = [("employee_id", employee_id), ("task", task)].into_py_dict(context.py())?;
    for key in scope_keys!(context; user_id, tenant_id, mod_id, session_id, conversation_id,
                            task_id, run_id, agent_run_id, step_id, node_id)
    {
        scope.set_item(key, identity(context, key)?)?;
    }
    Ok(scope)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_assignment_scope_matches(
    saved: &Row<'_>,
    context: &Row<'_>,
    lineage: &Row<'_>,
    frozen: &Row<'_>,
    required: &Row<'_>,
) -> PyResult<bool> {
    for key in scope_keys!(context; user_id, tenant_id) {
        if identity(saved, key)?.as_any().ne(identity(context, key)?)? {
            return Ok(false);
        }
    }
    let none = saved.py().None().into_bound(saved.py());
    for key in scope_keys!(context; mod_id, active_mod_id, session_id, conversation_id,
                            workspace_root, workspace_path, run_id, step_id, node_id)
    {
        let value = saved.get_item(key)?;
        if value.as_ref().unwrap_or(&none).ne(context.get_item(key)?)? {
            return Ok(false);
        }
    }
    Ok(crate::permission::execution_scope_matches(saved, lineage)?
        && crate::permission::execution_scope_matches(frozen, required)?)
}

// A queued child is an identity link only. Terminal links must also agree
// with the original child's status and output before the host reads proof.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_handoff_link<'py>(
    linked: &Bound<'py, PyAny>,
    child: &Bound<'py, PyAny>,
    context: &Row<'py>,
    expected: &Row<'py>,
) -> PyResult<bool> {
    use crate::context::View;
    if !linked.is_object() {
        return Ok(false);
    }
    let status = linked.field("status")?;
    status.hash()?; // Preserve refusal of malformed, unhashable state tags.
    if matches!(
        status.string(),
        Some("completed" | "failed" | "cancelled" | "rejected")
    ) && (status.ne(child.getattr("status")?)?
        || linked
            .field("final_output")?
            .ne(child.getattr("final_output")?)?)
    {
        return Ok(false);
    }
    for key in [
        "parent_task_id",
        "parent_run_id",
        "tenant_id",
        "employee_id",
    ] {
        if linked.field(key)?.ne(context.as_any().field(key)?)? {
            return Ok(false);
        }
    }
    for key in scope_keys!(context; tenant_id, user_id, employee_id, parent_task_id) {
        if identity(context, key)?
            .as_any()
            .ne(expected.as_any().get_item(key)?)?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_spawn<'py>(
    params: &Row<'py>,
    depends_on: Vec<String>,
    ids: &Row<'py>,
    validate: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let parents = parents(depends_on.iter().map(String::as_str), |key| {
        ids.get_item(key)
    })?
    .ok_or_else(|| PyValueError::new_err("拆分提案依赖的 task_id 不存在"))?;
    let input = dict_field!(params, "input").cast_into::<PyDict>()?;
    for (key, _) in input.iter() {
        check_input(key.extract()?).map_err(PyValueError::new_err)?;
    }
    // Reuse the plan validator's exact sites. Only the detached input is mutated.
    let py = params.py();
    let paths = PySet::empty(py)?;
    let kwargs = [("paths", &paths)].into_py_dict(py)?;
    let error = validate.call((params, PySet::new(py, &depends_on)?), Some(&kwargs))?;
    if error.is_truthy()? {
        return Err(PyValueError::new_err(error.unbind()));
    }
    for path in paths.iter() {
        let mut keys = path.extract::<Vec<Bound<'_, PyAny>>>()?;
        let key = keys
            .pop()
            .ok_or_else(|| PyValueError::new_err("参数引用路径无效"))?;
        let target = keys
            .into_iter()
            .try_fold(params.clone().into_any(), |obj, k| obj.get_item(k))?;
        let text = target.get_item(&key)?;
        let bound = bind_references(text.extract()?, |id| {
            ids.as_any().get_item(id)?.extract::<String>()
        })?;
        target.set_item(&key, bound)?;
    }
    Ok(parents)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<EmployeeGraph>()?;
    m.add_function(wrap_pyfunction!(employee_request_scope, m)?)?;
    m.add_function(wrap_pyfunction!(employee_assignment_scope_matches, m)?)?;
    m.add_function(wrap_pyfunction!(employee_handoff_link, m)?)?;
    m.add_function(wrap_pyfunction!(employee_spawn, m)?)
}

#[test]
fn child_work_uses_only_the_original_task_map() {
    let resolve = |id: &str| Ok::<_, ()>((id == "local").then_some("task_1"));
    assert_eq!(parents(["local"], resolve), Ok(Some(vec!["task_1"])));
    assert_eq!(parents(["local", "unknown"], resolve), Ok(None));
    assert!(check_input("owner_id").is_err() && check_input("_private").is_err());
    assert!(check_input("content").is_ok());
    let text = bind_references("{{ steps.local.value }}", |id| {
        resolve(id)?.map(str::to_owned).ok_or(())
    });
    assert_eq!(text.as_deref(), Ok("{{task_1.value}}"));
}

#[test]
fn reciprocal_duties_share_only_reachable_external_prerequisites() {
    let rows = [
        ("lead", vec!["peer", "review"]),
        ("peer", vec!["lead", "stock"]),
        ("review", vec!["sales", "stock"]),
        ("sales", vec!["review"]),
        ("stock", vec![]),
        ("outsider", vec!["peer", "outsider"]),
    ]
    .into_iter()
    .map(|(id, deps)| (id.to_owned(), deps.into_iter().map(String::from).collect()))
    .collect();
    let graph = EmployeeGraph::new(rows, HashSet::new());
    let (tasks, groups) = graph.context("lead");
    assert_eq!(
        groups.unwrap(),
        [vec!["lead", "peer"], vec!["review", "sales"]]
    );
    assert_eq!(
        graph.order("lead"),
        ["stock", "peer", "sales", "review", "lead"]
    );
    for (id, deps) in tasks {
        match id.as_str() {
            "stock" => assert!(deps.is_empty()),
            "lead" | "peer" => assert_eq!(deps, ["stock", "sales", "review"]),
            "sales" | "review" => assert_eq!(deps, ["stock"]),
            _ => panic!("unreachable employee"),
        }
    }
}

#[test]
fn deep_employee_dependencies_do_not_recurse() {
    let rows = (1..10001)
        .map(|i| (i.to_string(), vec![(i - 1).to_string()]))
        .collect();
    let graph = EmployeeGraph::new(rows, HashSet::new());
    let (tasks, groups) = graph.context("10000");
    assert_eq!(tasks.len(), 10001);
    assert_eq!(tasks[0].0, "0");
    assert!(groups.is_none());
}
