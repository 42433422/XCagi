//! As in Codex thread_spawn::prepare, a proposal supplies work, not a caller
//! identity. Resolve local names only against the parent's frozen task map.
use crate::verification::Row;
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

// Only the actor and tenant have historically accepted numeric and text
// forms interchangeably. The plan digest serializes *all* fields as text.
macro_rules! scope_keys {
    ($row:expr; $($key:ident),+) => { [$(pyo3::intern!($row.py(), stringify!($key))),+] };
}

fn identity<'py>(row: &Row<'py>, key: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyString>> {
    if let Some(value) = row.get_item(key)? {
        if value.is_truthy()? {
            return value.str();
        }
    }
    Ok(PyString::new(row.py(), ""))
}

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

fn bind(text: &str, ids: &Row<'_>) -> PyResult<String> {
    static REFERENCE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\{\{[\s\x1c-\x1f]*(?:(?:node_outputs|outputs|steps|nodes)\.)*([^{}.\[]*)([^{}]*?)[\s\x1c-\x1f]*\}\}").unwrap()
    });
    let mut result = String::with_capacity(text.len());
    let mut start = 0;
    for capture in REFERENCE.captures_iter(text) {
        let span = capture.get(0).unwrap();
        result.push_str(&text[start..span.start() + 2]);
        result.push_str(ids.as_any().get_item(&capture[1])?.extract::<&str>()?);
        result.push_str(&capture[2]);
        result.push_str("}}");
        start = span.end();
    }
    result.push_str(&text[start..]);
    Ok(result)
}

#[pyfunction]
fn employee_spawn<'py>(
    params: &Row<'py>,
    depends_on: Vec<String>,
    ids: &Row<'py>,
    validate: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let mut parents = Vec::with_capacity(depends_on.len());
    for local in &depends_on {
        parents.push(
            ids.get_item(local)?
                .ok_or_else(|| PyValueError::new_err("拆分提案依赖的 task_id 不存在"))?,
        );
    }
    let input = dict_field!(params, "input").cast_into::<PyDict>()?;
    let reserved = CONTROL.split_ascii_whitespace();
    for (key, _) in input.iter() {
        let name = key.extract::<&str>()?;
        if name.starts_with('_') || reserved.clone().any(|field| name == field) {
            return Err(PyValueError::new_err(
                "拆分输入不能覆盖执行身份、权限或再次提交拆分",
            ));
        }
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
        target.set_item(&key, bind(target.get_item(&key)?.extract::<&str>()?, ids)?)?;
    }
    Ok(parents)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(employee_request_scope, m)?)?;
    m.add_function(wrap_pyfunction!(employee_assignment_scope_matches, m)?)?;
    m.add_function(wrap_pyfunction!(employee_spawn, m)?)
}
