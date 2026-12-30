//! Like Codex rollout_reconstruction::select_input_compaction, a later
//! incomplete receipt cannot be replaced by an older, convenient success.
//! XCAGI additionally binds the original graph, tenant and stopped lease.
use crate::{
    context::View,
    outcomes::Receipt,
    plan::{can_replay, required, same_call, Record},
};

const OBSERVABLE: [&str; 4] = ["blocked", "failed", "running", "unknown"];
const DONE: [&str; 3] = ["queued", "observed", "not_recoverable"];
const MAX_ATTEMPT: u64 = i64::MAX as u64 - 1;

fn checkpoint_due<V: crate::context::Meter>(
    state: &V,
    due: impl Fn(&V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    if state.is_null() {
        return Ok(true);
    }
    if !state.is_object() {
        return Ok(false);
    }
    if let Some(n) = state.get("attempt")? {
        let Some(count) = n.count(0)? else {
            return Ok(false);
        };
        if V::compare(&count, &state.constant(MAX_ATTEMPT))?.is_gt() {
            return Ok(false);
        }
    }
    for key in ["next_attempt_at", "lease_until"] {
        if let Some(value) = state.get(key)? {
            if !due(&value)? {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

/// Only the original owner of an enterprise observation may settle it.
/// A delegated Xiao X child cannot recover the parent's business result.
pub fn enterprise_due<V: Receipt + crate::context::Meter>(
    meta: &V,
    due: impl Fn(&V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    let ctx = meta.field("runtime_context")?;
    let state = meta.field("enterprise_outcome_recovery")?;
    Ok(ctx.marked("enterprise_cognition")?
        && !(ctx.field("source")?.equals("xiaox_runtime")?
            && ctx.marked("parent_run_id")?
            && !meta.field("runtime_type")?.equals("xiaox")?)
        && !state.field("status")?.equals("recorded")?
        && checkpoint_due(&state, due)?)
}

/// Like Codex try_claim_stage1_job, recheck the current watermark and lease
/// before claiming. The host still has to fence the original SQL queue row.
pub fn eligible<V: crate::verification::Report>(
    status: &V,
    meta: &V,
    due: impl Fn(&V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    if !status.string().is_some_and(|s| OBSERVABLE.contains(&s))
        || !meta
            .field("verification")?
            .text("protocol", crate::verification::PROTOCOL)?
    {
        return Ok(false);
    }
    let state = meta.field("verification_recovery")?;
    if !checkpoint_due(&state, due)? {
        return Ok(false);
    }
    let current = state.field("status")?;
    if !current.is_null() && !current.is_string() {
        return Ok(false);
    }
    let Some(label) = current.string().filter(|s| DONE.contains(s)) else {
        return Ok(true);
    };
    // Only these historical observations can be revisited. An invalid marker
    // must not authorize another read of an already checked delivery.
    let reason = state.field("reason_code")?;
    let checked = state.field("para_ack_checked")?;
    Ok(
        (label == "observed" && reason.equals("verification_finalization_blocked")?)
            || (label == "not_recoverable"
                && reason.equals("verification_receipt_not_observable")?
                && (checked.is_null() || checked.is_false())
                && meta
                    .field("runtime_context")?
                    .text("source", "super_employee")?),
    )
}

pub fn observed<V: View>(report: &V) -> Result<bool, V::Error> {
    report.field("steps")?.every(|step| {
        let status = step.field("status")?;
        if status.is_list() || status.is_object() {
            return Ok(false);
        }
        Ok(matches!(status.string(), Some("verified" | "not_required"))
            || step
                .field("code")?
                .equals("original_delivery_observed_execution_unsettled")?)
    })
}

#[cfg_attr(feature="python", pyo3::pyfunction(signature=(attempt, goal=false)))]
pub fn verification_delay(attempt: u64, goal: bool) -> f64 {
    crate::task::backoff(attempt.min(6) as i32, 5., 2., if goal { 60. } else { 300. })
}

pub type Targets<R> = (Vec<(R, R)>, &'static str);

/// Bind all latest calls before any observation. Missing step identities
/// invalidate the entire batch, including earlier successful calls.
pub fn reverification_targets<K, R: Record + Receipt>(
    latest: impl IntoIterator<Item = (K, R)>,
    lookup: impl Fn(K) -> Result<Option<R>, R::Error>,
    pending: impl Fn(&R) -> Result<bool, R::Error>,
    error: impl Fn(&R) -> Result<bool, R::Error>,
    admission: impl Fn(&R) -> Result<bool, R::Error>,
    delivery: impl Fn(&R, &R) -> Result<bool, R::Error>,
) -> Result<Targets<R>, R::Error> {
    let mut bound = vec![];
    for (id, call) in latest {
        let Some(meta) = call.attribute("metadata")? else {
            continue;
        };
        if !meta.dictionary()? || !meta.marked("verification_contract")? {
            continue;
        }
        let Some(step) = lookup(id)? else {
            return Ok((vec![], "verification_step_missing"));
        };
        bound.push((step, call));
    }
    if bound.is_empty() {
        return Ok((bound, "verification_contract_missing"));
    }
    let mut proof = "";
    let mut selected = Vec::with_capacity(bound.len());
    for (step, call) in bound {
        if attr_eq(&step, "status", "completed")? && attr_eq(&call, "status", "completed")? {
            let Some(output) = call.attribute("output")? else {
                continue;
            };
            if pending(&output)? {
                if proof.is_empty() {
                    proof = "pending";
                }
            } else if !output.dictionary()?
                || !output.yes("success")?
                || (error(&output)?
                    && !(attr_eq(&call, "tool_id", "enterprise_cognition")?
                        && attr_eq(&call, "action", "plan")?
                        && admission(&output)?))
            {
                continue;
            }
        } else if delivery(&step, &call)? {
            proof = "delivery";
        } else {
            continue;
        }
        selected.push((step, call));
    }
    Ok((selected, proof))
}

fn attr_eq<R: Record>(row: &R, field: &'static str, value: &'static str) -> Result<bool, R::Error> {
    required!(row, field).equals(value)
}

pub fn stopped_queue_matches<R: Record + Receipt>(
    row: &R,
    identity: impl Fn(usize) -> Result<R, R::Error>,
    parked: bool,
) -> Result<bool, R::Error> {
    for (i, name) in ["run_id", "task_id", "user_id", "tenant_id"]
        .into_iter()
        .enumerate()
    {
        if !required!(row, name).same(&identity(i)?)? {
            return Ok(false);
        }
    }
    let state = required!(row, "state");
    state.hash_check()?;
    let failed = state.equals("failed")?;
    Ok(
        (failed || state.equals("unknown")? || (parked && state.equals("blocked")?))
            && (parked || attr_eq(row, "last_error_code", "needs_verification")?)
            && !required!(row, "lease_owner").truthy()?
            && !required!(row, "lease_expires_at").truthy()?
            && required!(row, "finished_at").truthy()? == failed,
    )
}

pub fn replayable<R: Record>(node: &R, step: &R, spec: &R) -> Result<bool, R::Error> {
    Ok(same_call(node, step)?
        && can_replay(step, spec)?
        && required!(node, "idempotent").truthy()?
        && attr_eq(node, "risk", "low")?)
}

// A stopped run may have retries. A checkpoint requires one call per
// completed step and untouched successors.
pub fn original_receipts_match<R: Record>(
    steps: impl IntoIterator<Item = Result<R, R::Error>>,
    checkpoint: bool,
    plan: impl FnOnce(&[R]) -> Result<bool, R::Error>,
    latest: impl Fn(&R) -> Result<Option<R>, R::Error>,
    clean: impl Fn(R) -> Result<bool, R::Error>,
    binding: impl Fn(R, R, R) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    let mut completed = Vec::new();
    let mut pending = Vec::new();
    for step in steps {
        let step = step?;
        let status = required!(step, "status");
        if status.equals("completed")? {
            completed.push(step);
        } else if checkpoint && status.equals("pending")? {
            pending.push(step);
        } else if checkpoint || !status.equals("skipped")? {
            return Ok(false);
        }
    }
    if completed.is_empty() || (checkpoint && (pending.is_empty() || !plan(&completed)?)) {
        return Ok(false);
    }
    for step in pending {
        for key in [
            "attempt_count",
            "started_at",
            "finished_at",
            "output",
            "error",
            "repair_history",
        ] {
            if required!(step, key).truthy()? {
                return Ok(false);
            }
        }
    }
    for step in completed {
        let Some(call) = latest(&step)? else {
            return Ok(false);
        };
        if !attr_eq(&call, "status", "completed")? {
            return Ok(false);
        }
        let output = required!(call, "output");
        let meta = required!(call, "metadata");
        if !meta.dictionary()? {
            return Ok(false);
        }
        let contract = meta.field("verification_contract")?;
        if !checkpoint && (!contract.truthy()? || !output.same(&required!(step, "output"))?) {
            return Ok(false);
        }
        if !clean(output)? || (checkpoint && !binding(step, call, contract)?) {
            return Ok(false);
        }
    }
    Ok(true)
}

#[test]
fn recovery_requires_due_valid_evidence() {
    use serde_json::{json, Value};
    let check = |state: Value| {
        let meta = json!({"verification":{"protocol":crate::verification::PROTOCOL},"verification_recovery":state});
        eligible(&&json!("blocked"), &&meta, |t| {
            Ok(t.as_u64().is_some_and(|n| n <= 10))
        })
        .unwrap()
    };
    assert!(check(json!({"attempt":MAX_ATTEMPT,"lease_until":10})));
    assert!(!check(json!({"attempt":MAX_ATTEMPT+1})));
    assert!(!check(json!({"lease_until":11})));
    assert!(!observed(&&json!({"steps":[]})).unwrap());
    assert!(!observed(
        &&json!({"steps":[{"status":[], "code":"original_delivery_observed_execution_unsettled"}]})
    )
    .unwrap());
    assert_eq!(verification_delay(u64::MAX, true), 60.);
    assert_eq!(verification_delay(u64::MAX, false), 300.);
}

#[test]
fn no_reverification_across_tenants_or_while_leased() {
    use serde_json::json;
    let mut row = json!({"run_id":1,"task_id":2,"user_id":3,"tenant_id":4,"state":"blocked","finished_at":null,"lease_owner":null,"lease_expires_at":null});
    let ids = json!([1, 2, 3, 4]);
    let matches =
        |row: &serde_json::Value| stopped_queue_matches(&row, |i| Ok(&ids[i]), true).unwrap();
    assert!(matches(&row));
    row["lease_owner"] = json!("worker");
    assert!(!matches(&row));
    row["lease_owner"] = json!(null);
    row["tenant_id"] = json!(5);
    assert!(!matches(&row));
}

#[cfg(feature = "python")]
pub(crate) use python::{by_step, register};
#[cfg(feature = "python")]
mod python {
    use crate::plan::plan_bindings;
    use crate::runtime_receipts::attr;
    use crate::verification::Row;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet},
    };

    type Obj<'py> = Bound<'py, PyAny>;
    type Checkpoint<'py> = (Obj<'py>, Obj<'py>, Obj<'py>, Obj<'py>);

    // Checkpoint identity fences the original execution, not subsequent observations.
    // Reuse the record serializers so status normalization and Mod fields stay intact.
    #[pyfunction]
    fn checkpoint_readback_facts<'py>(run: &Obj<'py>) -> PyResult<Row<'py>> {
        let py = run.py();
        let facts = PyDict::new(py);
        macro_rules! metadata {
            ($item:ident, $($field:literal),+ $(; $extra:path)?) => {{
                let src = attr!($item, "metadata").cast_into::<PyDict>()?;
                let selected = PyDict::new(py);
                $(selected.set_item(intern!(py, $field), dict_field!(&src, $field))?;)+
                $(for key in $extra {
                    selected.set_item(key, src.get_item(key)?)?;
                })?
                selected
            }};
        }
        for key in ["run_id", "user_id", "created_at", "message", "plan_id"] {
            facts.set_item(key, run.getattr(key)?)?;
        }
        let meta = metadata!(
            run,
            "plan",
            "checkpoint",
            "runtime_context",
            "task_context",
            "task_request",
            "execution_authorization_scope",
            "control",
            "react_progress",
            "cost_units_total",
            "ai_cost_units_total",
            "ai_cost_budget_invalid_fields"; crate::cost::LIMITS
        );
        facts.set_item("metadata", meta)?;
        for (field, source) in [
            ("steps", "steps"),
            ("calls", "tool_calls"),
            ("llm_calls", "llm_calls"),
        ] {
            let rows = PyList::empty(py);
            for item in run.getattr(source)?.try_iter()? {
                let item = item?;
                let row = item.call_method0(intern!(py, "to_dict"))?;
                if field == "llm_calls" {
                    rows.append(row)?;
                    continue;
                }
                let data = row.cast::<PyDict>()?.copy()?;
                if field == "calls" {
                    data.set_item(
                        intern!(py, "metadata"),
                        metadata!(
                            item,
                            "verification_contract",
                            "verification_output_sha256",
                            "attempt_count",
                            "idempotency_key",
                            "billing_status",
                            "authorization_permission"
                        ),
                    )?;
                } else if data.contains(intern!(py, "observations"))? {
                    data.del_item(intern!(py, "observations"))?;
                }
                rows.append(data)?;
            }
            facts.set_item(field, rows)?;
        }
        Ok(facts)
    }

    #[pyfunction(name = "latest_by_step")]
    pub(crate) fn by_step<'py>(items: &Obj<'py>) -> PyResult<Row<'py>> {
        let latest = PyDict::new(items.py());
        for item in items.try_iter()? {
            let item = item?;
            latest.set_item(attr!(item, "step_id"), item)?;
        }
        Ok(latest)
    }

    #[pyfunction]
    fn reverification_targets<'py>(
        run: &Obj<'py>,
        pending: &Obj<'py>,
        error: &Obj<'py>,
        admission: &Obj<'py>,
        delivery: &Obj<'py>,
        para: &Obj<'py>,
    ) -> PyResult<super::Targets<Obj<'py>>> {
        let steps = by_step(&attr!(run, "steps"))?;
        let latest = by_step(&attr!(run, "tool_calls"))?;
        super::reverification_targets(
            latest.iter(),
            |id| steps.get_item(id),
            |output| pending.call1((output,))?.is_truthy(),
            |output| error.call1((output,))?.is_truthy(),
            |output| admission.call1((output,))?.is_truthy(),
            |step, call| {
                Ok(delivery.call1((run, step, call))?.is_truthy()?
                    || para.call1((step, call))?.is_truthy()?)
            },
        )
    }

    #[pyfunction]
    fn stopped_queue_matches<'py>(
        row: &Obj<'py>,
        identity: &Obj<'py>,
        parked: bool,
    ) -> PyResult<bool> {
        super::stopped_queue_matches(row, |i| identity.get_item(i), parked)
    }

    #[pyfunction]
    #[pyo3(signature=(run, clean, checkpoint=None))]
    fn original_receipts_match<'py>(
        run: &Obj<'py>,
        clean: &Obj<'py>,
        checkpoint: Option<Checkpoint<'py>>,
    ) -> PyResult<bool> {
        let steps = attr!(run, "steps");
        let calls = attr!(run, "tool_calls");
        let latest = by_step(&calls)?;
        super::original_receipts_match(
            steps.try_iter()?,
            checkpoint.is_some(),
            |completed| {
                let Some((plan, policy, spec, _)) = &checkpoint else {
                    return Ok(false);
                };
                if latest.len() != calls.len()? {
                    return Ok(false);
                }
                let ids = PySet::empty(run.py())?;
                for step in completed {
                    ids.add(attr!(step, "step_id"))?;
                }
                if !ids.eq(latest.call_method0("keys")?)?
                    || !policy.call1((run, plan))?.is_truthy()?
                {
                    return Ok(false);
                }
                let nodes = attr!(plan, "nodes");
                let Some(index) = plan_bindings(&nodes, &steps)? else {
                    return Ok(false);
                };
                for node in nodes.try_iter()? {
                    let node = node?;
                    let step = index.as_any().get_item(attr!(node, "node_id"))?;
                    let contract = spec.call1((attr!(step, "tool_id"), attr!(step, "action")))?;
                    if !super::replayable(&node, &step, &contract)? {
                        return Ok(false);
                    }
                }
                Ok(true)
            },
            |step| latest.get_item(attr!(step, "step_id")),
            |output| clean.call1((output,))?.is_truthy(),
            |step, call, contract| match &checkpoint {
                Some((_, _, _, binding)) => binding.call1((run, step, call, contract))?.is_truthy(),
                None => Ok(false),
            },
        )
    }

    #[pyfunction]
    fn reverification_eligible(run: &Obj<'_>, now: f64) -> PyResult<bool> {
        if !now.is_finite() || now < 0. {
            return Ok(false);
        }
        super::eligible(&attr!(run, "status"), &attr!(run, "metadata"), |time| {
            Ok(crate::review_schedule::valid_recovery_time(time)? && time.le(now)?)
        })
    }
    #[pyfunction]
    fn enterprise_outcome_due(meta: &Obj<'_>, now: f64) -> PyResult<bool> {
        Ok(now.is_finite()
            && now >= 0.
            && super::enterprise_due(meta, |time| {
                Ok(crate::review_schedule::valid_recovery_time(time)? && time.le(now)?)
            })?)
    }
    #[pyfunction]
    fn receipts_observed(report: &Obj<'_>) -> PyResult<bool> {
        super::observed(report)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("REVERIFICATION_MAX_ATTEMPT", super::MAX_ATTEMPT)?;
        m.add(
            "REVERIFICATION_DONE",
            pyo3::types::PyTuple::new(m.py(), super::DONE)?,
        )?;
        m.add(
            "REVERIFICATION_STATES",
            pyo3::types::PyTuple::new(m.py(), super::OBSERVABLE)?,
        )?;
        native_functions!(m;
            reverification_eligible, enterprise_outcome_due, receipts_observed,
            super::verification_delay, reverification_targets, stopped_queue_matches,
            original_receipts_match, checkpoint_readback_facts, by_step,
        )
    }
}
