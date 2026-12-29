//! Codex reconstructs the surviving history for the original thread and
//! revision. XCAGI also binds the submitted plan and its live registry view.
//! A replay can display evidence, but never re-enter dispatch.
use crate::context::View;

const UNBOUND: &str = "工作流检查点未绑定当前审批计划，拒绝恢复；请重新规划并审批";
const CHANGED: &str = "工作流检查点计划版本已变化，拒绝恢复；请重新规划并审批";
type Admission<T, V> = Result<(T, V), String>;

/// Read the current registry only after establishing submission identity.
/// Return the exact validated snapshot, without hashing a second copy.
pub fn restore<V: View, T>(
    prior: &V,
    submitted: impl FnOnce() -> Result<V, V::Error>,
    refresh: impl FnOnce(&V, bool) -> Result<Admission<T, V>, V::Error>,
) -> Result<Admission<T, V>, V::Error> {
    if !prior.is_object() || !prior.field("passed")?.is_true() {
        return Ok(Err(UNBOUND.into()));
    }
    let input = submitted()?;
    if !input.is_string() || !prior.field("submitted_plan_sha256")?.same(&input)? {
        return Ok(Err(UNBOUND.into()));
    }
    let registry = prior.field("registry_validated")?.is_true();
    let prepared = refresh(&input, registry)?;
    if let Ok((_, audit)) = &prepared {
        let digest = audit.field("plan_sha256")?;
        if !digest.is_string() || !digest.same(&prior.field("plan_sha256")?)? {
            return Ok(Err(CHANGED.into()));
        }
    }
    Ok(prepared)
}

pub fn save_terminal(success: bool, state: Option<&str>) -> bool {
    success || matches!(state, Some("waiting_user" | "waiting_approval" | "blocked"))
}

pub fn replay_success(has_results: bool, state: Option<&str>) -> bool {
    has_results && state == Some("completed")
}

#[cfg(feature = "python")]
pub(crate) use host::register;

#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::{
        exceptions::PyValueError,
        intern,
        prelude::*,
        types::{PyDict, PyList},
    };
    type Obj<'p> = Bound<'p, PyAny>;

    #[pyfunction]
    fn workflow_restore<'p>(
        prior: &Obj<'p>,
        plan: &Obj<'p>,
        fingerprint: &Obj<'p>,
        refresh: &Obj<'p>,
    ) -> PyResult<(Option<Obj<'p>>, Obj<'p>)> {
        let result = restore(
            prior,
            || fingerprint.call1((plan,)),
            |submitted, registry| {
                let (candidate, detail): (Option<Obj<'p>>, Obj<'p>) =
                    refresh.call1((submitted, registry))?.extract()?;
                Ok(match candidate {
                    Some(plan) => Ok((plan, detail)),
                    None => Err(detail.extract()?),
                })
            },
        )?;
        match result {
            Ok((plan, audit)) => Ok((Some(plan), audit)),
            Err(reason) => Ok((None, reason.into_pyobject(plan.py())?.into_any())),
        }
    }

    #[pyfunction]
    fn workflow_save_terminal(success: bool, state: &Obj<'_>) -> bool {
        save_terminal(success, state.string())
    }
    #[pyfunction]
    fn workflow_replay_success(has_results: bool, state: &Obj<'_>) -> bool {
        replay_success(has_results, state.string())
    }

    // Codex AdditionalContextStore::extend retains unrelated keys. XCAGI also
    // validates untouched state and copies each changed accumulator before use.
    #[pyfunction]
    fn merge_workflow_state<'p>(
        result: &Bound<'p, PyDict>,
        fields: &Bound<'p, PyDict>,
        writes: &Bound<'p, PyDict>,
        matches: &Obj<'p>,
        describe: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyDict>> {
        merge(result, fields, writes, matches, describe, None)?;
        Ok(result.clone())
    }

    // Project in declaration order before calling any user-defined type predicate.
    // The host owns this unpublished delta. Replacing values preserves its key order.
    #[pyfunction]
    fn workflow_node_update(
        update: &Bound<'_, PyDict>,
        fields: &Bound<'_, PyDict>,
        output: &Obj<'_>,
        internal: &Obj<'_>,
        matches: &Obj<'_>,
        describe: &Obj<'_>,
    ) -> PyResult<()> {
        for key in fields.as_any().try_iter()? {
            let key = key?;
            if !internal.contains(&key)? && output.contains(&key)? {
                update.set_item(&key, output.get_item(&key)?)?;
            }
        }
        merge(update, fields, update, matches, describe, Some(internal))
    }

    fn merge(
        result: &Bound<'_, PyDict>,
        fields: &Bound<'_, PyDict>,
        writes: &Bound<'_, PyDict>,
        matches: &Obj<'_>,
        describe: &Obj<'_>,
        internal: Option<&Obj<'_>>,
    ) -> PyResult<()> {
        let py = result.py();
        let retained = internal.is_none() && !result.is_empty();
        for (source, writing) in [(writes, true), (fields, false)] {
            if !writing && !retained {
                break;
            }
            for entry in source
                .as_any()
                .call_method0(intern!(py, "items"))?
                .try_iter()?
            {
                let (key, item): (Obj<'_>, Obj<'_>) = entry?.extract()?;
                if internal
                    .map(|keys| keys.contains(&key))
                    .transpose()?
                    .unwrap_or(false)
                {
                    continue;
                }
                let (field, value) = if writing {
                    let Some(field) = fields.get_item(&key)?.filter(|f| !f.is_none()) else {
                        result.set_item(key, item)?;
                        continue;
                    };
                    (field, item)
                } else {
                    if writes.contains(&key)? {
                        continue;
                    }
                    let Some(old) = result.get_item(&key)?.filter(|v| !v.is_none()) else {
                        continue;
                    };
                    (item, old)
                };
                let mode = field.getattr(intern!(py, "merge"))?;
                let append = mode.eq(intern!(py, "append"))?;
                let merge = mode.eq(intern!(py, "merge_dict"))?;
                if !merge && (writing || !append) {
                    if writing && !append && !mode.eq(intern!(py, "set"))? {
                        return Err(PyValueError::new_err(format!("未知 merge 语义 '{mode}'")));
                    }
                    let ty = field.getattr(intern!(py, "type"))?;
                    let untyped = ty.is_none() || append && ty.is(py.get_type::<PyList>());
                    if !untyped && !matches.call1((&value, &ty))?.is_truthy()? {
                        let what = if append { " 'append' 元素" } else { " " };
                        let expected = describe.call1((ty,))?;
                        let actual = describe.call1((value.get_type(),))?;
                        return Err(PyValueError::new_err(format!("StateSchema 字段 '{key}'{what}类型不符: 期望 {expected}, 实际 {actual}")));
                    }
                }
                if !append && !merge {
                    if writing && internal.is_none() {
                        result.set_item(key, value)?;
                    }
                    continue;
                }
                let existing = if internal.is_some() {
                    None
                } else {
                    result.get_item(&key)?.filter(|v| !v.is_none())
                };
                let kind = if append { "list" } else { "dict" };
                let stage = if writing { "" } else { "校验" };
                let invalid = |slot: &str, v: &Obj<'_>| -> PyResult<()> {
                    let actual = v.get_type().name()?;
                    Err(PyValueError::new_err(format!("StateSchema 字段 '{key}' '{mode}' {stage}失败: {slot}不是 {kind} (实际 {actual})")))
                };
                if writing && merge && !value.is_object() {
                    invalid("写入值", &value)?;
                }
                if let Some(old) = existing.as_ref().filter(|old| {
                    if append {
                        !old.is_list()
                    } else {
                        !old.is_object()
                    }
                }) {
                    invalid("当前值", old)?;
                }
                if !writing {
                    continue;
                }
                if append {
                    let next = match existing {
                        Some(old) => py
                            .get_type::<PyList>()
                            .call1((old,))?
                            .cast_into::<PyList>()?,
                        None => PyList::empty(py),
                    };
                    next.append(value)?;
                    result.set_item(key, next)?;
                } else {
                    let next = match existing {
                        Some(old) => old.cast::<PyDict>()?.copy()?,
                        None => PyDict::new(py),
                    };
                    next.update(value.cast::<PyDict>()?.as_mapping())?;
                    result.set_item(key, next)?;
                }
            }
        }
        Ok(())
    }

    native_functions!(pub(crate) register;
        merge_workflow_state, workflow_node_update,
        workflow_restore, workflow_save_terminal, workflow_replay_success,
    );
}

#[test]
fn restore_requires_both_identities_and_keeps_waits_out_of_replay_success() {
    use serde_json::json;
    let old = json!({"passed":true,"submitted_plan_sha256":"submitted","registry_validated":true,"plan_sha256":"effective"});
    let input = json!("submitted");
    let stale = json!("another");
    let drift = json!({"plan_sha256":"another"});
    let check = |id, audit| {
        restore(
            &&old,
            || Ok(id),
            |_, registered| {
                assert!(registered);
                Ok(Ok((1, audit)))
            },
        )
        .unwrap()
    };
    assert_eq!(check(&input, &old).unwrap().0, 1);
    assert_eq!(check(&input, &drift).unwrap_err(), CHANGED);
    assert_eq!(
        restore::<_, usize>(&&old, || Ok(&stale), |_, _| unreachable!())
            .unwrap()
            .unwrap_err(),
        UNBOUND
    );
    let missing = json!({"passed":true, "submitted_plan_sha256":"submitted","plan_sha256":null});
    assert_eq!(
        restore(&&missing, || Ok(&input), |_, _| Ok(Ok((1, &missing))))
            .unwrap()
            .unwrap_err(),
        CHANGED
    );
    for state in ["waiting_user", "waiting_approval", "blocked"] {
        assert!(save_terminal(false, Some(state)));
        assert!(!replay_success(true, Some(state)));
    }
    assert!(!save_terminal(false, Some("failed")));
    assert!(!replay_success(false, Some("completed")));
}
