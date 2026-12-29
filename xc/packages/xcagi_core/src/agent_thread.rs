//! Codex 0.171.0 thread_spawn and agent/control/spawn distinguish a parent
//! from the role it delegates. The original SQL run owns the lineage.

use crate::context::View;

// The Python adapter interns these same names. Native dispatch needs only strings.
macro_rules! fields {
    ($($group:ident: $($key:ident)+;)+ | $($other:ident)+) => {
        $(const $group: &[&str] = &[$(stringify!($key)),+];)+

        #[cfg(feature = "python")]
        fn host_key<'py>(py: Python<'py>, key: &str) -> &'py Bound<'py, PyString> {
            match key {
                $($(stringify!($key) => intern!(py, stringify!($key)),)+)+
                $(stringify!($other) => intern!(py, stringify!($other)),)+
                _ => unreachable!("undeclared thread field"),
            }
        }
    };
}
#[cfg(feature = "python")]
use pyo3::{intern, prelude::*, types::PyString};
fields! {
    COMMON: user_id actor_id tenant_id mod_id active_mod_id _actor_authorization
        _mod_authorization session_id conversation_id _conversation_revision workspace_id;
    ROLE: employee_id employee_tool_allowlist _employee_gate_contract workspace_root;
    GRANTS: _credential_authorization _employee_event_binding;
    LINEAGE: parent_run_id parent_task_id root_run_id;
    | owner local_user_id node_id step_id run_id turn_id client_request_id
        task_id title attempt workspace_path isolation
}
const REQUEST: &[&str] = &[
    "tenant_id",
    "mod_id",
    "active_mod_id",
    "employee_id",
    "parent_run_id",
    "node_id",
    "step_id",
    "turn_id",
    "owner",
];

/// Request deduplication survives authorization revisions. For the durable
/// identity only absent grants are omitted, all other missing keys are null.
pub fn identity_fields(request: bool) -> impl Iterator<Item = (&'static str, bool)> {
    let fields: &[&[&str]] = if request {
        &[REQUEST]
    } else {
        &[&["owner"], COMMON, ROLE, LINEAGE]
    };
    let grants = if request { &[][..] } else { GRANTS };
    fields
        .iter()
        .copied()
        .flatten()
        .map(|&name| (name, false))
        .chain(grants.iter().map(|&name| (name, true)))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Rule {
    Identifier,
    Exact,
    OriginalStep,
}

/// The parent authorizes a distinct employee scope. Only a direct resume
/// reuses the role and checks any supplied step against its original value.
pub fn owner_matches<E>(
    ancestor: bool,
    mut present: impl FnMut(&'static str) -> Result<bool, E>,
    mut check: impl FnMut(&'static str, Rule) -> Result<bool, E>,
) -> Result<bool, E> {
    let role = if ancestor { &[][..] } else { ROLE };
    for &key in [COMMON, GRANTS, &["local_user_id"], role]
        .into_iter()
        .flatten()
    {
        let rule = match key {
            "user_id" | "tenant_id" => Rule::Identifier,
            _ => Rule::Exact,
        };
        if !check(key, rule)? {
            return Ok(false);
        }
    }
    if !ancestor && present("employee_id")? && present("parent_run_id")? {
        return Ok(check("step_id", Rule::OriginalStep)? && check("node_id", Rule::OriginalStep)?);
    }
    Ok(true)
}

#[derive(Debug, PartialEq, Eq)]
pub enum Turn<T> {
    Employee { parent: T, step: T },
    Client(T),
}

/// Correlate siblings separately and retry against the same immediate parent.
pub fn turn<T, E>(
    mut active: impl FnMut(&'static str) -> Result<Option<T>, E>,
) -> Result<Option<Turn<T>>, E> {
    let mut first = |key, fallback| match active(key)? {
        Some(value) => Ok(Some(value)),
        None => active(fallback),
    };
    if let Some(step) = first("step_id", "node_id")? {
        if let Some(parent) = first("run_id", "parent_run_id")? {
            return Ok(Some(Turn::Employee { parent, step }));
        }
    }
    if active("turn_id")?.is_some() {
        return Ok(None);
    }
    Ok(active("client_request_id")?.map(Turn::Client))
}

/// Codex ThreadMetadataBuilder projects a closed list of fields. Preserve the
/// first usable XCAGI binding before trimming, including historical aliases.
pub fn task_bindings<V: View>(
    context: &V,
    previous: &V,
    mut emit: impl FnMut(&'static str, V, usize) -> Result<(), V::Error>,
) -> Result<(), V::Error> {
    const FIELDS: &[(&str, &[&str], usize)] = &[
        ("task_id", &["task_id"], 160),
        ("title", &["task_title"], 80),
        ("conversation_id", &["conversation_id", "session_id"], 160),
        ("root_run_id", &["root_run_id"], 96),
        ("parent_run_id", &["parent_run_id"], 96),
        ("attempt", &["task_attempt"], 0),
        (
            "workspace_id",
            &["workspace_id", "workspace", "mod_id"],
            160,
        ),
        (
            "workspace_path",
            &["worktree_path", "workspace_path", "cwd"],
            1024,
        ),
        ("isolation", &["workspace_isolation"], 48),
        ("turn_id", &["turn_id"], 160),
        ("client_request_id", &["client_request_id"], 160),
    ];
    'field: for &(name, aliases, limit) in FIELDS {
        for &key in aliases {
            if let Some(value) = context.get(key)? {
                if value.truthy()? {
                    emit(name, value, limit)?;
                    continue 'field;
                }
            }
        }
        emit(name, previous.field(name)?, limit)?;
    }
    Ok(())
}

/// Only pre-lineage standalone runs may identify their own root for learning.
/// A malformed or missing source must never borrow the live request's task ID.
pub fn learning_root<V: View>(task: &V, meta: &V, intent: &V) -> Result<Option<bool>, V::Error> {
    let valid = |v: &V| {
        v.string()
            .is_some_and(|s| !crate::runtime_receipts::trim(s).is_empty())
    };
    if !valid(&task.field("task_id")?) {
        return Ok(None);
    }
    if let Some(root) = task.get("root_run_id")? {
        return Ok(valid(&root).then_some(false));
    }
    let runtime = meta.field("runtime_context")?;
    let kind = meta.field("runtime_type")?;
    if (runtime.truthy()? && !runtime.is_object())
        || intent.equals("xiaox.runtime")?
        || kind.is_object()
        || kind.is_list()
        || matches!(kind.string(), Some("xiaox" | "codex"))
    {
        return Ok(None);
    }
    for source in [task, &runtime] {
        for &name in LINEAGE {
            if source.field(name)?.truthy()? {
                return Ok(None);
            }
        }
    }
    Ok(Some(true))
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::verification::Row;
    type Obj<'py> = Bound<'py, PyAny>;
    use pyo3::types::{PyDict, PyInt};

    #[pyfunction(signature=(context, owner, *, request=false))]
    fn thread_identity<'py>(
        context: &Row<'py>,
        owner: &Obj<'py>,
        request: bool,
    ) -> PyResult<Row<'py>> {
        let identity = PyDict::new(context.py());
        for (field, optional) in identity_fields(request) {
            let key = host_key(context.py(), field);
            if field == "owner" {
                identity.set_item(key, owner)?;
                continue;
            }
            let value = context.get_item(key)?;
            if !optional || value.is_some() {
                identity.set_item(key, value)?;
            }
        }
        Ok(identity)
    }

    #[pyfunction]
    fn thread_owner_patch<'py>(
        stored: &Row<'py>,
        request: &Row<'py>,
        ancestor: bool,
    ) -> PyResult<Option<Row<'py>>> {
        let patch = PyDict::new(request.py());
        let valid_id = |value: &Obj<'_>| {
            value.is_exact_instance_of::<PyInt>() || value.is_exact_instance_of::<PyString>()
        };
        let allowed = owner_matches(
            ancestor,
            |field| match stored.get_item(host_key(stored.py(), field))? {
                Some(v) => v.is_truthy(),
                None => Ok(false),
            },
            |key, rule| {
                let key = host_key(request.py(), key);
                let new = request.get_item(key)?;
                if rule == Rule::OriginalStep {
                    return match new {
                        Some(v) => Ok(!v.ne(stored.get_item(key)?)?),
                        None => Ok(true),
                    };
                }
                let matches = match (stored.get_item(key)?, &new) {
                    (Some(a), Some(b))
                        if rule == Rule::Identifier && valid_id(&a) && valid_id(b) =>
                    {
                        a.str()?.as_any().eq(b.str()?)?
                    }
                    (Some(a), Some(b)) => a.eq(b)?,
                    (Some(v), None) => v.is_none(),
                    (None, Some(v)) => v.is_none(),
                    _ => true,
                };
                if matches && new.is_some() {
                    patch.set_item(key, new)?;
                }
                Ok(matches)
            },
        )?;
        Ok(allowed.then_some(patch))
    }

    #[pyfunction]
    fn employee_thread_context<'py>(
        context: &Row<'py>,
        employee: &Bound<'py, PyString>,
        digest: &Obj<'py>,
        workspace: Option<&Obj<'py>>,
    ) -> PyResult<Row<'py>> {
        let ctx = context.copy()?;
        ctx.set_item(intern!(ctx.py(), "employee_id"), employee)?;
        ctx.set_item(
            intern!(ctx.py(), "source"),
            intern!(ctx.py(), "employee_runtime"),
        )?;
        if let Some(root) = workspace {
            ctx.set_item(intern!(ctx.py(), "workspace_root"), root)?;
        }
        let source = turn(|key| -> PyResult<_> {
            match context.get_item(host_key(context.py(), key))? {
                Some(value) if value.is_truthy()? => Ok(Some(value)),
                _ => Ok(None),
            }
        })?;
        match source {
            Some(Turn::Employee { parent, step }) => {
                ctx.set_item(intern!(ctx.py(), "parent_run_id"), &parent)?;
                let id = digest.call1(((parent, employee, step),))?;
                ctx.set_item(intern!(ctx.py(), "turn_id"), format!("employee_{id}"))?;
            }
            Some(Turn::Client(id)) => ctx.set_item(intern!(ctx.py(), "turn_id"), id)?,
            None => {}
        }
        Ok(ctx)
    }

    #[pyfunction]
    fn task_descriptor<'py>(
        run: &Obj<'py>,
        context: &Obj<'py>,
        previous: &Obj<'py>,
    ) -> PyResult<Row<'py>> {
        use pyo3::types::PySlice;
        let py = run.py();
        let out = PyDict::new(py);
        let strip = |value: Bound<'py, PyAny>| value.str()?.call_method0(intern!(py, "strip"));
        let run_id = run.getattr(intern!(py, "run_id"))?;
        task_bindings(context, previous, |key, value, limit| {
            let name = host_key(py, key);
            if key == "attempt" {
                return out.set_item(name, value);
            }
            let mut text = if value.is_truthy()? {
                strip(value)?
            } else {
                match key {
                    "turn_id" | "client_request_id" => return Ok(()),
                    "task_id" | "root_run_id" => strip(run_id.clone())?,
                    "title" => {
                        let message = run.getattr(intern!(py, "message"))?;
                        if message.is_truthy()? {
                            strip(message)?
                        } else {
                            intern!(py, "").clone().into_any()
                        }
                    }
                    "isolation" => {
                        return out.set_item(
                            name,
                            if context.field("worktree_path")?.truthy()? {
                                intern!(py, "worktree")
                            } else {
                                intern!(py, "business_workspace")
                            },
                        )
                    }
                    _ => return out.set_item(name, intern!(py, "")),
                }
            };
            let size = text.len()?;
            if size > limit {
                text = text.get_item(PySlice::new(py, 0, limit as isize, 1))?;
            }
            match key {
                "turn_id" | "client_request_id" if size == 0 => return Ok(()),
                "title" if size == 0 => {
                    let end = run_id.get_item(PySlice::new(py, -8, isize::MAX, 1))?;
                    return out.set_item(name, intern!(py, "智能任务 ").as_any().add(end)?);
                }
                "title" if size >= limit => {
                    let mut source = context.field("task_title")?;
                    if !source.is_truthy()? {
                        source = run.getattr(intern!(py, "message"))?;
                    }
                    if source.is_truthy()? && strip(source)?.len()? > limit {
                        text = text.call_method0(intern!(py, "rstrip"))?.add("…")?;
                    }
                }
                _ => (),
            }
            out.set_item(name, text)
        })?;
        Ok(out)
    }

    #[pyfunction]
    fn source_task_root<'a>(
        task: &Obj<'a>,
        meta: &Obj<'a>,
        intent: &Obj<'a>,
    ) -> PyResult<Option<bool>> {
        learning_root(task, meta, intent)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(task_descriptor, m)?)?;
        m.add_function(wrap_pyfunction!(source_task_root, m)?)?;
        m.add_function(wrap_pyfunction!(thread_owner_patch, m)?)?;
        m.add_function(wrap_pyfunction!(thread_identity, m)?)?;
        m.add_function(wrap_pyfunction!(employee_thread_context, m)?)
    }
}

#[test]
fn resume_cannot_borrow_a_sibling_or_its_grants() {
    let accepts = |ancestor, changed| {
        owner_matches(ancestor, |_| Ok::<_, ()>(true), |key, _| Ok(key != changed)).unwrap()
    };
    for key in ["tenant_id", "session_id", "_credential_authorization"] {
        assert!(!accepts(true, key) && !accepts(false, key));
    }
    for key in ["employee_id", "workspace_root", "step_id", "node_id"] {
        assert!(accepts(true, key) && !accepts(false, key));
    }
    assert!(
        identity_fields(false).any(|(key, optional)| optional && key == "_employee_event_binding")
    );
    assert!(!identity_fields(true).any(|(key, _)| key == "_employee_event_binding"));
}

#[test]
fn a_fresh_parent_outranks_inherited_lineage_and_client_ids() {
    use std::collections::HashMap;
    let mut ctx = HashMap::from([
        ("run_id", 1),
        ("parent_run_id", 2),
        ("node_id", 3),
        ("client_request_id", 4),
    ]);
    let select = |ctx: &HashMap<_, _>| turn(|key| Ok::<_, ()>(ctx.get(key).copied())).unwrap();
    assert_eq!(select(&ctx), Some(Turn::Employee { parent: 1, step: 3 }));
    ctx.remove("run_id");
    ctx.insert("step_id", 5);
    assert_eq!(select(&ctx), Some(Turn::Employee { parent: 2, step: 5 }));
    ctx.remove("parent_run_id");
    assert_eq!(select(&ctx), Some(Turn::Client(4)));
    ctx.insert("turn_id", 6);
    assert_eq!(select(&ctx), None);
}
