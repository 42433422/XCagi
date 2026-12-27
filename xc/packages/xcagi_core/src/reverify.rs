//! Like Codex rollout_reconstruction::select_input_compaction, a later
//! incomplete receipt cannot be replaced by an older, convenient success.
//! XCAGI additionally binds the original graph, tenant and stopped lease.
use crate::plan::{can_replay_interrupted_read, plan_bindings, same_planned_call};
use crate::runtime_receipts::attr;
use crate::verification::{flag, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PySet},
};

type Obj<'py> = Bound<'py, PyAny>;
type Checkpoint<'py> = (Obj<'py>, Obj<'py>, Obj<'py>, Obj<'py>);

fn by_step<'py>(items: &Obj<'py>) -> PyResult<Row<'py>> {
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
) -> PyResult<(Bound<'py, PyList>, &'static str)> {
    let steps = by_step(&attr!(run, "steps"))?;
    let latest = by_step(&attr!(run, "tool_calls"))?;
    let selected = PyList::empty(run.py());
    let mut bound = Vec::new();
    for (id, call) in latest.iter() {
        if !attr!(call, metadata, "verification_contract").is_truthy()? {
            continue;
        }
        let Some(step) = steps.get_item(id)? else {
            return Ok((selected, "verification_step_missing"));
        };
        bound.push((step, call));
    }
    if bound.is_empty() {
        return Ok((selected, "verification_contract_missing"));
    }
    // A parallel failure is never promoted to success. A lost acknowledgement
    // may only be observed via its adapter with a stopped queue proof.
    let mut proof = "";
    for (step, call) in bound {
        if attr!(step, "status").eq("completed")? && attr!(call, "status").eq("completed")? {
            let output = attr!(call, "output");
            if pending.call1((&output,))?.is_truthy()? {
                if proof.is_empty() {
                    proof = "pending";
                }
            } else if !flag(output.cast()?, "success", true)?
                || (error.call1((&output,))?.is_truthy()?
                    && !(attr!(call, "tool_id").eq("enterprise_cognition")?
                        && attr!(call, "action").eq("plan")?
                        && admission.call1((output,))?.is_truthy()?))
            {
                continue;
            }
        } else if delivery.call1((run, &step, &call))?.is_truthy()?
            || para.call1((&step, &call))?.is_truthy()?
        {
            proof = "delivery";
        } else {
            continue;
        }
        selected.append((step, call))?;
    }
    Ok((selected, proof))
}

#[pyfunction]
fn stopped_queue_matches(row: &Obj<'_>, identity: &Obj<'_>, parked: bool) -> PyResult<bool> {
    let names = ["run_id", "task_id", "user_id", "tenant_id"];
    for (pos, name) in names.into_iter().enumerate() {
        if !row.getattr(name)?.eq(identity.get_item(pos)?)? {
            return Ok(false);
        }
    }
    let state = attr!(row, "state");
    state.hash()?;
    let failed = state.eq("failed")?;
    Ok(
        (failed || state.eq("unknown")? || (parked && state.eq("blocked")?))
            && (parked || attr!(row, "last_error_code").eq("needs_verification")?)
            && !attr!(row, "lease_owner").is_truthy()?
            && !attr!(row, "lease_expires_at").is_truthy()?
            && attr!(row, "finished_at").is_truthy()? == failed,
    )
}

// A stopped run may have retries. A checkpoint requires one call per
// completed step and untouched successors.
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
    let mut completed = Vec::new();
    let mut pending = Vec::new();
    for step in steps.try_iter()? {
        let step = step?;
        let status = attr!(step, "status");
        if status.eq("completed")? {
            completed.push(step);
        } else if checkpoint.is_some() && status.eq("pending")? {
            pending.push(step);
        } else if checkpoint.is_some() || !status.eq("skipped")? {
            return Ok(false);
        }
    }
    if completed.is_empty() {
        return Ok(false);
    }
    if let Some((plan, policy, spec, _)) = &checkpoint {
        if pending.is_empty() || latest.len() != calls.len()? {
            return Ok(false);
        }
        let ids = PySet::empty(run.py())?;
        for step in &completed {
            ids.add(attr!(step, "step_id"))?;
        }
        if !ids.eq(latest.call_method0("keys")?)? || !policy.call1((run, plan))?.is_truthy()? {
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
            if !same_planned_call(&node, &step)?
                || !can_replay_interrupted_read(&step, &contract)?
                || !attr!(node, "idempotent").is_truthy()?
                || !attr!(node, "risk").eq("low")?
            {
                return Ok(false);
            }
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
                if step.getattr(key)?.is_truthy()? {
                    return Ok(false);
                }
            }
        }
    }
    for step in completed {
        let Some(call) = latest.get_item(attr!(step, "step_id"))? else {
            return Ok(false);
        };
        if !attr!(call, "status").eq("completed")? {
            return Ok(false);
        }
        let output = attr!(call, "output");
        let contract = attr!(call, metadata, "verification_contract");
        if checkpoint.is_none() && (!contract.is_truthy()? || !output.eq(attr!(step, "output"))?) {
            return Ok(false);
        }
        if !clean.call1((output,))?.is_truthy()? {
            return Ok(false);
        }
        if let Some((_, _, _, binding)) = &checkpoint {
            if !binding.call1((run, step, call, contract))?.is_truthy()? {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(reverification_targets, m)?)?;
    m.add_function(wrap_pyfunction!(stopped_queue_matches, m)?)?;
    m.add_function(wrap_pyfunction!(original_receipts_match, m)?)
}
