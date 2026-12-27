//! As in Codex thread_spawn::prepare, a proposal supplies work, not a caller
//! identity. Resolve local names only against the parent's frozen task map.
use crate::verification::Row;
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{IntoPyDict, PySet},
};
use regex::Regex;
use std::sync::LazyLock;

const CONTROL: &str = "assignments children chain execute_limit runtime_context permissions
    user_id tenant_id owner_id mod_id active_mod_id task_id run_id agent_run_id step_id node_id
    parent_task_id parent_run_id root_task_id root_run_id contract_digest contract_sha256";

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
    for key in dict_field!(params, "input")
        .cast::<pyo3::types::PyDict>()?
        .keys()
        .iter()
    {
        let name = key.extract::<&str>()?;
        if name.starts_with('_')
            || CONTROL
                .split_ascii_whitespace()
                .any(|reserved| name == reserved)
        {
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
    m.add_function(wrap_pyfunction!(employee_spawn, m)?)
}
