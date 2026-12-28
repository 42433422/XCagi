//! One non-recursive walk for tool audit, registry and chat projections.
//! Compared with Codex secrets/src/sanitizer.rs. XCAGI registry substitutions
//! retain the host's exact Unicode expression and historical replacement text.
use pyo3::{
    exceptions::PyRecursionError,
    intern,
    prelude::*,
    types::{PyDict, PyFrozenSet, PyList, PyString},
};
use std::collections::HashSet;

type Obj<'py> = Bound<'py, PyAny>;
const PARTS: [&str; 5] = ["password", "secret", "token", "api_key", "authorization"];

enum View<'a, 'py> {
    Audit(bool),
    Public(&'a Bound<'py, PyFrozenSet>, &'a Obj<'py>),
    Registry(&'a Obj<'py>, &'a Obj<'py>),
}

impl<'py> View<'_, 'py> {
    fn project(&self, root: &Obj<'py>) -> PyResult<Obj<'py>> {
        let py = root.py();
        let mut stack = vec![];
        let mut active = HashSet::new();
        let mask = intern!(py, "***").as_any();
        let replacement = intern!(py, "[redacted]");
        // Allocate detached containers on entry, fill them in source order.
        // Remove a container from the active path on exit, so aliases are legal.
        macro_rules! shell {
            ($v:expr, $coverage:expr) => {{
                let value = $v;
                if value.is_instance_of::<PyDict>() || value.is_instance_of::<PyList>() {
                    let out = if value.is_instance_of::<PyDict>() {
                        PyDict::new(py).into_any()
                    } else {
                        PyList::empty(py).into_any()
                    };
                    stack.push((value.clone(), Some(out.clone()), $coverage));
                    out
                } else if let Ok(text) = value.cast::<PyString>() {
                    if let View::Registry(_, pattern) = self {
                        pattern
                            .call_method1(intern!(py, "sub"), (replacement, text))?
                            .into_any()
                    } else {
                        let s = text.to_string_lossy();
                        if s.chars()
                            .take(3)
                            .flat_map(char::to_lowercase)
                            .eq("sk-".chars())
                            || s.get(..7)
                                .is_some_and(|p| p.eq_ignore_ascii_case("bearer "))
                        {
                            mask.clone()
                        } else {
                            value.clone()
                        }
                    }
                } else {
                    value.clone()
                }
            }};
        }
        let result = shell!(root, false);
        while let Some((node, out, coverage)) = stack.pop() {
            let id = node.as_ptr() as usize;
            let Some(out) = out else {
                active.remove(&id);
                continue;
            };
            if !active.insert(id) {
                return Err(PyRecursionError::new_err("cyclic tool receipt"));
            }
            stack.push((node.clone(), None, false));
            if let Ok(items) = node.cast::<PyList>() {
                let dest = out.cast::<PyList>()?;
                for item in items.iter() {
                    dest.append(shell!(&item, false))?;
                }
                continue;
            }
            let source = node.cast::<PyDict>()?;
            let dest = out.cast::<PyDict>()?;
            if let View::Public(_, draft) = self {
                if let Some(proposal) = source.get_item(*draft)? {
                    if let Ok(obj) = proposal.cast::<PyDict>() {
                        if obj.contains(intern!(py, "paragraphs"))? {
                            continue;
                        }
                    }
                }
            }
            for (key, item) in source.iter() {
                let name = key.str()?;
                if matches!(self, View::Public(..) | View::Audit(true))
                    && name.to_string_lossy().starts_with('_')
                {
                    continue;
                }
                let lower = name.call_method0(intern!(py, "lower"))?;
                if let View::Registry(keys, _) = self {
                    if keys.contains(lower.call_method1(intern!(py, "replace"), ("-", "_"))?)? {
                        dest.set_item(&name, replacement)?;
                        continue;
                    }
                } else {
                    if let View::Public(private, _) = self {
                        if private.contains(&lower)?
                            || (coverage && key.eq(intern!(py, "errors"))?)
                        {
                            continue;
                        }
                    }
                    let lowered = lower.cast::<PyString>()?.to_string_lossy();
                    if PARTS.iter().any(|part| lowered.contains(part)) {
                        dest.set_item(&name, mask)?;
                        continue;
                    }
                }
                let mut hide_errors = false;
                if let View::Public(_, draft) = self {
                    if key.eq(intern!(py, "description"))? {
                        if let Ok(params) = dict_field!(source, "params").cast::<PyDict>() {
                            if params.contains(*draft)? {
                                continue;
                            }
                        }
                    }
                    if key.eq(intern!(py, "message"))?
                        && dict_field!(source, "event_type")
                            .eq(intern!(py, "runtime.model.failure"))?
                    {
                        dest.set_item(&name, intern!(py, "模型请求未完成"))?;
                        continue;
                    }
                    hide_errors =
                        key.eq(intern!(py, "goal_coverage"))? && item.is_instance_of::<PyDict>();
                }
                dest.set_item(&name, shell!(&item, hide_errors))?;
            }
        }
        Ok(result)
    }
}

#[pyfunction(signature=(value, *, omit_private=false))]
fn redact<'py>(value: &Obj<'py>, omit_private: bool) -> PyResult<Obj<'py>> {
    View::Audit(omit_private).project(value)
}
#[pyfunction]
fn project_runtime<'py>(
    value: &Obj<'py>,
    private: &Bound<'py, PyFrozenSet>,
    draft: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    View::Public(private, draft).project(value)
}
#[pyfunction]
fn project_registry<'py>(
    value: &Obj<'py>,
    keys: &Obj<'py>,
    pattern: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    View::Registry(keys, pattern).project(value)
}

/// Reject ambiguous keys at every nesting level before JSON object construction
/// discards them. Keep the caller's number parser and exact diagnostic.
#[pyfunction(signature=(pairs, message="duplicate JSON key"))]
fn unique_json_object<'py>(pairs: &Bound<'py, PyList>, message: &str) -> PyResult<Obj<'py>> {
    let obj = pairs.py().get_type::<PyDict>().call1((pairs,))?;
    if obj.len()? != pairs.len() {
        return Err(pyo3::exceptions::PyValueError::new_err(message.to_owned()));
    }
    Ok(obj)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(unique_json_object, m)?)?;
    m.add_function(wrap_pyfunction!(redact, m)?)?;
    m.add_function(wrap_pyfunction!(project_registry, m)?)?;
    m.add_function(wrap_pyfunction!(project_runtime, m)?)
}
