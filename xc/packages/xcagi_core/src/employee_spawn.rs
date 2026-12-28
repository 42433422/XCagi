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
    for (source, expected) in [(saved, lineage), (frozen, required)] {
        for (key, value) in expected.iter() {
            let actual = source.get_item(key)?;
            if actual.as_ref().unwrap_or(&none).ne(value)? {
                return Ok(false);
            }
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
    m.add_function(wrap_pyfunction!(employee_request_scope, m)?)?;
    m.add_function(wrap_pyfunction!(employee_assignment_scope_matches, m)?)?;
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
