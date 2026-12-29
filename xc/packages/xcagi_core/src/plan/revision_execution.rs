//! Codex ToolRegistry checks the live admission after potentially blocking
//! reviews. XCAGI additionally fences SQL plan swaps and preserves completed
//! receipts even when a replacement tool is no longer installed.
use crate::{context::Meter, dimensions::RunData, plan::attempt::version};

type Reason = &'static str;
type Scope<V> = Option<(Vec<V>, V)>;

/// A missing tool cannot start a replacement, but an already completed
/// node may retain its original digest after the tool leaves the registry.
pub enum Binding<V> {
    Recorded(Option<V>),
    ApplyPolicy(V),
    Unavailable,
}

pub fn replacement<V: RunData>(
    previous: Option<V>,
    saved: impl FnOnce() -> Result<Option<V>, V::Error>,
    live: Option<V>,
) -> Result<Binding<V>, V::Error> {
    if let Some(old) = previous {
        if old.attr("status")?.equals("completed")? {
            let digest = match saved()? {
                Some(value) => Some(value),
                None => live.map(|spec| spec.attr("schema_digest")).transpose()?,
            };
            return Ok(Binding::Recorded(digest));
        }
    }
    Ok(live.map_or(Binding::Unavailable, Binding::ApplyPolicy))
}

fn pristine<V: RunData>(run: &V, step: &V) -> Result<bool, V::Error> {
    if run.attr("metadata")?.marked("plan_revision")? || run.attr("tool_calls")?.truthy()? {
        return Ok(false);
    }
    let status = run.attr("status")?;
    status.hash_check()?;
    if !matches!(status.string(), Some("queued" | "running")) {
        return Ok(false);
    }
    let mut found = false;
    for item in run.attr("steps")?.entries()? {
        let item = item?;
        if !item.attr("status")?.equals("pending")?
            || item.attr("attempt_count")?.truthy()?
            || item.attr("started_at")?.truthy()?
        {
            return Ok(false);
        }
        found = found || item.attr("step_id")?.same(&step.attr("step_id")?)?;
    }
    Ok(found)
}

pub fn denial<V: RunData + Meter>(
    run: &V,
    step: &V,
    current: Option<&V>,
    active: impl FnOnce(&V) -> Result<V, V::Error>,
) -> Result<Option<Reason>, V::Error> {
    let Some(current) = current else {
        return Ok((!pristine(run, step)?).then_some("original run missing before tool admission"));
    };
    let meta = current.attr("metadata")?;
    if meta.marked("non_retryable")? {
        let recovery = meta.field("recovery")?;
        if recovery.truthy()?
            && recovery.dictionary()?
            && recovery
                .field("state")?
                .equals("manual_reconciliation_required")?
        {
            return Ok(Some(
                "original effects require reconciliation before tool admission",
            ));
        }
    }
    // Reuse the publisher's exact non-negative integer comparison. Python
    // equality alone treats false as version zero and true as version one.
    let read = |metadata: &V| version(&metadata.field("plan_revision")?);
    let (Some(expected), Some(observed)) = (read(&run.attr("metadata")?)?, read(&meta)?) else {
        return Ok(Some("invalid plan revision version"));
    };
    if V::compare(&expected, &observed)?.is_eq() {
        let id = step.attr("step_id")?;
        id.hash_check()?;
        for item in active(current)?.entries()? {
            let candidate = item?.attr("step_id")?;
            candidate.hash_check()?;
            if candidate.same(&id)? {
                return Ok(None);
            }
        }
    }
    Ok(Some("plan revision superseded this tool admission"))
}

/// A failed step may itself be the retry target. Only block its dependants.
pub fn failures<V: RunData>(
    steps: &V,
    target: Option<&V>,
    impact: impl FnOnce(Vec<V>) -> Result<V, V::Error>,
) -> Result<Scope<V>, V::Error> {
    let mut failed = Vec::new();
    let mut ids = Vec::new();
    for row in steps.entries()? {
        let row = row?;
        if row.attr("status")?.equals("failed")? {
            ids.push(row.attr("node_id")?);
            failed.push(row);
        }
    }
    if ids.is_empty() {
        return Ok(None);
    }
    if let Some(target) = target {
        for id in &ids {
            if id.same(target)? {
                return Ok(None);
            }
        }
    }
    let scope = impact(ids)?;
    if let Some(target) = target {
        for id in scope.attr("affected_node_ids")?.entries()? {
            if id?.same(target)? {
                return Ok(Some((failed, scope)));
            }
        }
        return Ok(None);
    }
    Ok(Some((failed, scope)))
}

#[cfg(feature = "python")]
mod host {
    use super::Binding;
    use crate::{dimensions::RunData, schema::clone_contract};
    use pyo3::{
        exceptions::PyValueError,
        intern,
        prelude::*,
        types::{PyDict, PySet},
    };
    type Obj<'a> = Bound<'a, PyAny>;
    type Dict<'a> = Bound<'a, PyDict>;

    #[pyfunction]
    fn revision_start_denial<'p>(
        run: &Obj<'p>,
        step: &Obj<'p>,
        active: &Obj<'p>,
        current: Option<&Obj<'p>>,
    ) -> PyResult<Option<super::Reason>> {
        super::denial(run, step, current, |r| active.call1((r,)))
    }

    #[pyfunction]
    fn revision_failure_scope<'p>(
        steps: &Obj<'p>,
        plan: &Obj<'p>,
        impact: &Obj<'p>,
        target: Option<&Obj<'p>>,
    ) -> PyResult<super::Scope<Obj<'p>>> {
        super::failures(steps, target, |ids| impact.call1((plan, ids)))
    }

    #[pyfunction]
    fn freeze_launch_targets<'p>(
        nodes: &Obj<'p>,
        metadata: &Dict<'p>,
        load: &Obj<'p>,
    ) -> PyResult<()> {
        let py = nodes.py();
        let key = intern!(py, "desktop_app_targets");
        if metadata.contains(key)? {
            metadata.del_item(key)?;
        }
        let mut opens = Vec::new();
        for n in nodes.try_iter()? {
            let n = n?;
            if n.attr("tool_id")?.eq("desktop_automation")? && n.attr("action")?.eq("open_app")? {
                opens.push(n);
            }
        }
        if opens.is_empty() {
            return Ok(());
        }
        let (saved, profiles): (Dict<'p>, Dict<'p>) = load.call0()?.extract()?;
        let targets = PyDict::new(py);
        for node in opens {
            let id = node.attr("node_id")?;
            let app = dict_field!(node.attr("params")?.cast_into::<PyDict>()?, "app_id");
            if let Some(prior) = saved.get_item(&id)? {
                if prior.is_truthy()? && prior.get_item("app_id")?.eq(&app)? {
                    targets.set_item(id, clone_contract(&prior)?)?;
                    continue;
                }
            }
            let target = PyDict::new(py);
            target.set_item("app_id", &app)?;
            target.set_item("mac_bundle_id", "")?;
            if app.is_instance_of::<pyo3::types::PyString>() {
                if let Some(profile) = profiles.get_item(&app)? {
                    if let Some(bundle) = profile.cast::<PyDict>()?.get_item("mac_bundle_id")? {
                        target.set_item("mac_bundle_id", bundle)?;
                    }
                }
            }
            targets.set_item(id, target)?;
        }
        metadata.set_item(key, targets)
    }

    type Revision<'p> = (Dict<'p>, Dict<'p>, Bound<'p, PySet>, Obj<'p>);

    #[pyfunction]
    #[pyo3(signature=(nodes,specs,contracts=None,revision=None))]
    fn freeze_execution_specs<'p>(
        nodes: &Obj<'p>,
        specs: &Dict<'p>,
        contracts: Option<&Obj<'p>>,
        revision: Option<Revision<'p>>,
    ) -> PyResult<Dict<'p>> {
        let py = nodes.py();
        let digests = PyDict::new(py);
        let initial = if revision.is_none() {
            Some(
                contracts
                    .and_then(|v| v.cast::<PyDict>().ok())
                    .ok_or_else(|| PyValueError::new_err("node_contracts must be an object"))?,
            )
        } else {
            None
        };
        for node in nodes.try_iter()? {
            let node = node?;
            let id = node.attr("node_id")?;
            let tool = node.attr("tool_id")?;
            let action = node.attr("action")?;
            let spec = specs.get_item((&tool, &action))?.filter(|s| !s.is_none());
            if let Some((steps, prior, approvals, apply)) = &revision {
                match super::replacement(steps.get_item(&id)?, || prior.get_item(&id), spec)? {
                    Binding::Recorded(Some(digest)) => digests.set_item(id, digest)?,
                    Binding::Recorded(None) => {}
                    Binding::ApplyPolicy(spec) => {
                        digests.set_item(&id, spec.getattr(intern!(py, "schema_digest"))?)?;
                        apply.call1((&node, spec, approvals.contains(&id)?))?;
                    }
                    Binding::Unavailable => {
                        return Err(PyValueError::new_err(
                            "replacement capability contract is unavailable",
                        ))
                    }
                }
            } else if let Some(contracts) = initial {
                if let Some(spec) = &spec {
                    digests.set_item(&id, spec.getattr(intern!(py, "schema_digest"))?)?;
                }
                if contracts.contains(&id)? {
                    continue;
                }
                let contract = PyDict::new(py);
                contract.set_item("goal_refs", [&id])?;
                let desc = node.attr("description")?;
                if desc.is_truthy()? {
                    contract.set_item("acceptance", [desc])?;
                } else {
                    contract.set_item("acceptance", [format!("{tool}.{action}")])?;
                }
                let schema = match spec {
                    Some(spec) if spec.is_truthy()? => {
                        clone_contract(&spec.getattr(intern!(py, "output_schema"))?)?
                    }
                    _ => PyDict::new(py).into_any(),
                };
                contract.set_item("output_schema", schema)?;
                contracts.set_item(id, contract)?;
            }
        }
        Ok(digests)
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(revision_start_denial, m)?)?;
        m.add_function(wrap_pyfunction!(revision_failure_scope, m)?)?;
        m.add_function(wrap_pyfunction!(freeze_launch_targets, m)?)?;
        m.add_function(wrap_pyfunction!(freeze_execution_specs, m)?)
    }
}
#[cfg(feature = "python")]
pub(crate) use host::register;

#[test]
fn completed_receipts_survive_but_stale_attempts_never_open_a_tool() {
    use serde_json::json;
    let completed = json!({"status":"completed"});
    let digest = json!("prior");
    assert!(
        matches!(replacement(Some(&completed),||Ok(Some(&digest)),None).unwrap(),Binding::Recorded(Some(v)) if v==&digest)
    );
    assert!(matches!(
        replacement::<&serde_json::Value>(None, || unreachable!(), None).unwrap(),
        Binding::Unavailable
    ));
    let step = json!({"step_id":"a","status":"pending","attempt_count":0});
    let run = json!({"metadata":{},"steps":[step],"status":"running","tool_calls":[]});
    let swapped = json!({"metadata":{"plan_revision":{"version":1}}});
    assert!(denial(&&run, &&step, None, |_| unreachable!())
        .unwrap()
        .is_none());
    assert!(denial(&&run, &&step, Some(&&swapped), |_| unreachable!())
        .unwrap()
        .is_some());
}

#[test]
fn malformed_versions_never_reach_the_active_step_lookup() {
    use serde_json::json;
    let original = json!({"metadata":{}});
    for v in [
        json!(false),
        json!(true),
        json!(-1),
        json!(0.0),
        json!("0"),
        json!(null),
    ] {
        let malformed = json!({"metadata":{"plan_revision":{"version":v}}});
        for (before, after) in [
            (&original, &malformed),
            (&malformed, &original),
            (&malformed, &malformed),
        ] {
            assert_eq!(
                denial(&before, &before, Some(&after), |_| unreachable!()).unwrap(),
                Some("invalid plan revision version")
            );
        }
    }
}
