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
    use pyo3::prelude::*;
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

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(workflow_restore, m)?)?;
        m.add_function(wrap_pyfunction!(workflow_save_terminal, m)?)?;
        m.add_function(wrap_pyfunction!(workflow_replay_success, m)?)
    }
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
