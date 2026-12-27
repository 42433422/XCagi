//! Codex v2 ThreadActiveFlag separates approval from user input. A child
//! waiting for authorization must never turn into a parent credential prompt.
use crate::outcomes::{execution_wait_flags, step_approval};
use crate::runtime_receipts::{attr, clarification, mapping};
use crate::verification::{child, flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList},
};
type Obj<'py> = Bound<'py, PyAny>;

#[pyfunction]
fn run_input_reason(
    run: &Obj<'_>,
    children: &Bound<'_, PyList>,
    outputs: &Obj<'_>,
    envelopes: &Obj<'_>,
    check_auth: bool,
) -> PyResult<&'static str> {
    let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
    let mut required =
        dict_field!(mapping(&meta, "xiaox_runtime")?, "waiting_input").is_truthy()?;
    if !required {
        for step in attr!(run, "steps").try_iter()? {
            let step = step?;
            if attr!(step, "status").eq("waiting_user")? && clarification(&step)? {
                required = true;
                break;
            }
        }
    }
    for output in outputs.try_iter()? {
        let output = output?;
        if required && !check_auth {
            return Ok("input");
        }
        let (auth, input) = execution_wait_flags(&envelopes.call1((output,))?)?;
        if check_auth && auth {
            return Ok("authorization");
        }
        required |= input;
    }
    if !required {
        for row in children.iter() {
            if let Some(receipt) = child(row.cast()?, "receipt")? {
                if execution_wait_flags(&envelopes.call1((receipt,))?)?.1 {
                    return Ok("input");
                }
            }
        }
    }
    Ok(if required { "input" } else { "" })
}

#[pyfunction]
fn run_approval_status(
    run: &Obj<'_>,
    children: &Bound<'_, PyList>,
    envelopes: &Obj<'_>,
    request: &Obj<'_>,
    digest: &Obj<'_>,
) -> PyResult<&'static str> {
    const PRIORITY: [&str; 6] = [
        "pending",
        "rejected",
        "expired",
        "unknown",
        "approved",
        "not_required",
    ];
    let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
    if let Some(decision) = child(&meta, "approval_decision")? {
        let state = dict_field!(&decision, "decision");
        state.hash()?;
        if state.eq("rejected")? {
            return Ok("rejected");
        }
        if state.eq("expired")? {
            return Ok("expired");
        }
    }
    if attr!(run, "status").eq("waiting_user")?
        && dict_field!(&meta, "approval_timeout").is_truthy()?
    {
        return Ok("expired");
    }
    let mut best = PRIORITY.len() - 1;
    for row in children.iter() {
        let Some(receipt) = child(row.cast()?, "receipt")? else {
            continue;
        };
        let phase = dict_field!(mapping(&receipt, "state_dimensions")?, "approval_status");
        let value = phase.extract::<&str>().unwrap_or_default();
        match PRIORITY.iter().position(|s| *s == value) {
            Some(0) => return Ok("pending"),
            Some(rank) => best = best.min(rank),
            None if flag(&receipt, "pending_approval", true)? => return Ok("pending"),
            None => {}
        }
    }
    let steps = attr!(run, "steps");
    for step in steps.try_iter()? {
        let step = step?;
        if !attr!(step, "status").eq("waiting_user")? || clarification(&step)? {
            continue;
        }
        let evidence = step_approval(&envelopes.call1((attr!(step, "output"),))?)?;
        if evidence != "input" && request.call1((run, step, evidence))?.is_truthy()? {
            return Ok("pending");
        }
    }
    if let Some(receipt) = child(&meta, "approval_receipt")?.filter(|r| !r.is_empty()) {
        let id = dict_field!(&receipt, "step_id");
        for step in steps.try_iter()? {
            let step = step?;
            if !attr!(step, "step_id").eq(&id)? {
                continue;
            }
            let hash = digest.call1((attr!(step, "params"),))?;
            if dict_field!(&receipt, "tool_id").eq(attr!(step, "tool_id"))?
                && dict_field!(&receipt, "action").eq(attr!(step, "action"))?
                && dict_field!(&receipt, "params_sha256").eq(hash)?
            {
                return Ok("approved");
            }
            break;
        }
        return Ok("unknown");
    }
    Ok(PRIORITY[best])
}

fn verification(
    run: &Obj<'_>,
    meta: &Row<'_>,
    children: &Obj<'_>,
    proof: &Obj<'_>,
    summary: &Obj<'_>,
) -> PyResult<&'static str> {
    let job = mapping(meta, "runtime_goal_verification_task")?;
    let state = dict_field!(&job, "state");
    state.hash()?;
    for phase in ["running", "pending", "blocked", "cancelled"] {
        if state.eq(phase)? {
            return Ok(phase);
        }
    }
    if state.eq("needs_work")? {
        return Ok("failed");
    }
    if let Some(report) = child(meta, "runtime_goal_verification")?.filter(|r| !r.is_empty()) {
        let state = dict_field!(&report, "status");
        let direct = state.eq("not_required")?;
        if direct || (state.eq("verified")? && flag(&report, "accepted", true)?) {
            let valid = proof.call1((run, children, job, report))?.is_truthy()?;
            return Ok(match (valid, direct) {
                (false, _) => "inconclusive",
                (true, true) => "not_required",
                (true, false) => "passed",
            });
        }
        state.hash()?;
        return Ok(if state.eq("needs_work")? || state.eq("failed")? {
            "failed"
        } else {
            "inconclusive"
        });
    }
    if attr!(run, "steps").is_truthy()? {
        let report = summary.call1((run,))?;
        let state = report.get_item("status")?;
        state.hash()?;
        return Ok(match state.extract::<&str>() {
            Ok("verified") if report.get_item("accepted")?.is_truthy()? => "passed",
            Ok("not_required") if report.get_item("accepted")?.is_truthy()? => "not_required",
            Ok("failed") => "failed",
            Ok("pending") => "pending",
            Ok("inconclusive") => "inconclusive",
            _ => "not_started",
        });
    }
    Ok("not_started")
}

#[pyfunction]
fn run_projection(
    run: &Obj<'_>,
    children: &Obj<'_>,
    execution: &str,
    proof: &Obj<'_>,
    summary: &Obj<'_>,
    delivery: &Obj<'_>,
) -> PyResult<(&'static str, String)> {
    let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
    let status = verification(run, &meta, children, proof, summary)?;
    let delivered = delivery.call1((run,))?;
    let mut ready =
        attr!(run, "status").eq("completed")? && matches!(status, "passed" | "not_required");
    if ready && text(&meta, "runtime_type", "xiaox")? {
        let result = attr!(run, "final_output").cast_into::<PyDict>()?;
        ready = flag(&mapping(&result, "xiaox_result")?, "ok", true)?;
    }
    let phase = if delivered.is_none() {
        match execution {
            _ if ready => "ready",
            "completed" | "partial" => "withheld",
            _ => "not_started",
        }
    } else if !ready && delivered.eq("delivered")? {
        "withheld"
    } else {
        delivered.extract()?
    };
    Ok((status, phase.into()))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(run_approval_status, m)?)?;
    m.add_function(wrap_pyfunction!(run_input_reason, m)?)?;
    m.add_function(wrap_pyfunction!(run_projection, m)?)
}
