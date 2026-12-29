//! Codex v2 ThreadActiveFlag separates approval from user input. A child
//! waiting for authorization must never turn into a parent credential prompt.
use crate::{outcomes::Receipt, plan::Record};
use serde_json::Value;
type Text = &'static str;

/// Preserve model attributes, mapping access and lazy iteration separately.
pub trait RunData: Receipt + Record {
    fn attr(&self, key: Text) -> Result<Self, Self::Error> {
        Ok(self.attribute(key)?.unwrap_or_else(|| self.null()))
    }
    fn entries(&self) -> Result<impl Iterator<Item = Result<Self, Self::Error>>, Self::Error>;
    fn nonempty_object(&self) -> bool;
    fn item(&self, key: Text) -> Result<Self, Self::Error>;
    fn delivery(&self) -> Result<String, Self::Error>;
}
impl RunData for &Value {
    fn entries(&self) -> Result<impl Iterator<Item = Result<Self, Self::Error>>, Self::Error> {
        Ok(self.as_array().into_iter().flatten().map(Ok))
    }
    fn nonempty_object(&self) -> bool {
        self.as_object().is_some_and(|v| !v.is_empty())
    }
    fn item(&self, key: Text) -> Result<Self, Self::Error> {
        crate::context::View::field(self, key)
    }
    fn delivery(&self) -> Result<String, Self::Error> {
        Ok(self.as_str().unwrap_or("withheld").into())
    }
}

// Codex tasks::abort_taken_tasks preserves in-flight observations while aborting.
// XCAGI also freezes the original wait and fences unconfirmed business effects.
fn waiting<V: RunData>(state: V) -> Result<Option<Text>, V::Error> {
    state.hash_check()?;
    Ok([
        "waiting_user",
        "waiting_approval",
        "waiting_input",
        "waiting_auth",
    ]
    .into_iter()
    .find(|&s| Some(s) == state.string()))
}

pub fn resume<V: RunData>(run: &V) -> Result<Text, V::Error> {
    let control = run.attr("metadata")?.field("control")?;
    if control.truthy()? && control.dictionary()? {
        if let Some(saved) = waiting(control.field("resume_status")?)? {
            return Ok(saved);
        }
    }
    for step in run.attr("steps")?.entries()? {
        if step?.attr("status")?.equals("waiting_user")? {
            return Ok("waiting_user");
        }
    }
    Ok("queued")
}

/// Resume marker, replay fence, recovery reason, steps to skip and completed IDs.
pub type Control<V> = (Option<Text>, bool, Option<Text>, Vec<V>, Vec<V>);

pub fn control<V: RunData>(run: &V, cancel: bool, channel: &str) -> Result<Control<V>, V::Error> {
    let meta = run.attr("metadata")?;
    let status = run.attr("status")?;
    let mode = meta.field("trace_mode")?;
    mode.hash_check()?;
    let stream = (matches!(
        mode.string(),
        Some("legacy_planner_run" | "legacy_planner_run_with_tools")
    ) || matches!(
        channel,
        "compat_chat_stream" | "compat_chat_stream_langgraph"
    )) && matches!(status.string(), Some("planning" | "running" | "retrying"));
    let saved = if cancel {
        None
    } else {
        Some(waiting(status)?.unwrap_or("running"))
    };
    let mut recovery = stream.then_some("legacy_stream_control_unsettled");
    let employee =
        meta.marked("admin_employee_key")? && (stream || meta.marked("non_retryable")?);
    let (mut skipped, mut completed) = (vec![], vec![]);
    if employee || cancel {
        let steps = run.attr("steps")?;
        let mut iter = steps.entries()?.enumerate().peekable();
        while let Some((index, step)) = iter.next() {
            let step = step?;
            let phase = step.attr("status")?;
            if employee
                && index == 0
                && iter.peek().is_none()
                && phase.equals("running")?
                && !run.attr("final_output")?.marked("admin_employee_receipt")?
            {
                recovery = Some("employee_call_in_flight");
            }
            if !cancel {
                break;
            }
            phase.hash_check()?;
            match phase.string() {
                Some("pending" | "retrying" | "waiting_user") => skipped.push(step),
                Some("completed") => completed.push(step.attr("step_id")?),
                _ => {}
            }
        }
    }
    Ok((saved, stream, recovery, skipped, completed))
}

fn child<V: RunData>(row: &V) -> Result<Option<V>, V::Error> {
    if !row.dictionary()? {
        return Ok(None);
    }
    Ok(row.get("receipt")?.filter(|v| v.is_object()))
}

pub fn input_reason<V: RunData>(
    run: &V,
    children: impl Iterator<Item = V>,
    outputs: &V,
    check_auth: bool,
    clarify: impl Fn(&V) -> Result<bool, V::Error>,
    flags: impl Fn(V) -> Result<(bool, bool), V::Error>,
) -> Result<Text, V::Error> {
    let meta = run.attr("metadata")?;
    meta.dictionary()?;
    let mut required = meta.field("xiaox_runtime")?.marked("waiting_input")?;
    if !required {
        for step in run.attr("steps")?.entries()? {
            let step = step?;
            if step.attr("status")?.equals("waiting_user")? && clarify(&step)? {
                required = true;
                break;
            }
        }
    }
    for output in outputs.entries()? {
        let output = output?;
        if required && !check_auth {
            return Ok("input");
        }
        let (auth, input) = flags(output)?;
        if check_auth && auth {
            return Ok("authorization");
        }
        required |= input;
    }
    if !required {
        for row in children {
            if let Some(receipt) = child(&row)? {
                if flags(receipt)?.1 {
                    return Ok("input");
                }
            }
        }
    }
    Ok(if required { "input" } else { "" })
}

pub fn approval_status<V: RunData>(
    run: &V,
    children: impl Iterator<Item = V>,
    clarify: impl Fn(&V) -> Result<bool, V::Error>,
    evidence: impl Fn(V) -> Result<Text, V::Error>,
    request: impl Fn(V, Text) -> Result<bool, V::Error>,
    digest: impl Fn(V) -> Result<V, V::Error>,
) -> Result<Text, V::Error> {
    const PRIORITY: [Text; 6] = [
        "pending",
        "rejected",
        "expired",
        "unknown",
        "approved",
        "not_required",
    ];
    let meta = run.attr("metadata")?;
    if !meta.dictionary()? {
        return Ok("unknown");
    }
    if let Some(decision) = meta.get("approval_decision")?.filter(|v| v.is_object()) {
        let state = decision.field("decision")?;
        state.hash_check()?;
        for phase in ["rejected", "expired"] {
            if state.equals(phase)? {
                return Ok(phase);
            }
        }
    }
    if run.attr("status")?.equals("waiting_user")? && meta.marked("approval_timeout")? {
        return Ok("expired");
    }
    let mut best = PRIORITY.len() - 1;
    for row in children {
        let Some(receipt) = child(&row)? else {
            continue;
        };
        let phase = receipt
            .field("state_dimensions")?
            .field("approval_status")?;
        let value = phase.string();
        match PRIORITY.iter().position(|&s| Some(s) == value) {
            Some(0) => return Ok("pending"),
            Some(rank) => best = best.min(rank),
            None if receipt.yes("pending_approval")? => return Ok("pending"),
            None => {}
        }
    }
    let steps = run.attr("steps")?;
    for step in steps.entries()? {
        let step = step?;
        if !step.attr("status")?.equals("waiting_user")? || clarify(&step)? {
            continue;
        }
        let state = evidence(step.attr("output")?)?;
        if state != "input" && request(step, state)? {
            return Ok("pending");
        }
    }
    if let Some(receipt) = meta
        .get("approval_receipt")?
        .filter(|v| v.nonempty_object())
    {
        let id = receipt.field("step_id")?;
        for step in steps.entries()? {
            let step = step?;
            let Some(step_id) = step.attribute("step_id")? else {
                continue;
            };
            if !step_id.same(&id)? {
                continue;
            }
            let Some(params) = step.attribute("params")? else {
                break;
            };
            let hash = digest(params)?;
            let matches = |key| match step.attribute(key)? {
                Some(value) => receipt.field(key)?.same(&value),
                None => Ok(false),
            };
            if matches("tool_id")?
                && matches("action")?
                && receipt.field("params_sha256")?.same(&hash)?
            {
                return Ok("approved");
            }
            break;
        }
        return Ok("unknown");
    }
    Ok(PRIORITY[best])
}

fn verification<V: RunData>(
    run: &V,
    meta: &V,
    proof: impl FnOnce(V, V) -> Result<bool, V::Error>,
    summary: impl FnOnce() -> Result<V, V::Error>,
) -> Result<Text, V::Error> {
    let job = meta.field("runtime_goal_verification_task")?;
    let state = job.field("state")?;
    state.hash_check()?;
    for phase in ["running", "pending", "blocked", "cancelled"] {
        if state.equals(phase)? {
            return Ok(phase);
        }
    }
    if state.equals("needs_work")? {
        return Ok("failed");
    }
    if let Some(report) = meta
        .get("runtime_goal_verification")?
        .filter(|v| v.nonempty_object())
    {
        let state = report.field("status")?;
        let direct = state.equals("not_required")?;
        if direct || (state.equals("verified")? && report.yes("accepted")?) {
            return Ok(match (proof(job, report)?, direct) {
                (false, _) => "inconclusive",
                (true, true) => "not_required",
                (true, false) => "passed",
            });
        }
        state.hash_check()?;
        return Ok(if state.equals("needs_work")? || state.equals("failed")? {
            "failed"
        } else {
            "inconclusive"
        });
    }
    if run.attr("steps")?.truthy()? {
        let report = summary()?;
        let state = report.item("status")?;
        state.hash_check()?;
        return Ok(match state.string() {
            Some("verified") if report.item("accepted")?.truthy()? => "passed",
            Some("not_required") if report.item("accepted")?.truthy()? => "not_required",
            Some("failed") => "failed",
            Some("pending") => "pending",
            Some("inconclusive") => "inconclusive",
            _ => "not_started",
        });
    }
    Ok("not_started")
}

pub fn project<V: RunData>(
    run: &V,
    execution: &str,
    proof: impl FnOnce(V, V) -> Result<bool, V::Error>,
    summary: impl FnOnce() -> Result<V, V::Error>,
    delivery: impl FnOnce() -> Result<V, V::Error>,
) -> Result<(Text, String), V::Error> {
    let meta = run.attr("metadata")?;
    if !meta.dictionary()? {
        return Ok(("inconclusive", "withheld".into()));
    }
    let status = verification(run, &meta, proof, summary)?;
    let delivered = delivery()?;
    let mut ready =
        run.attr("status")?.equals("completed")? && matches!(status, "passed" | "not_required");
    if ready && meta.field("runtime_type")?.string() == Some("xiaox") {
        let result = run.attr("final_output")?;
        ready = result.dictionary()? && result.field("xiaox_result")?.yes("ok")?;
    }
    let phase = if delivered.is_null() {
        match execution {
            _ if ready => "ready",
            "completed" | "partial" => "withheld",
            _ => "not_started",
        }
    } else if !ready && delivered.equals("delivered")? {
        "withheld"
    } else {
        return Ok((status, delivered.delivery()?));
    };
    Ok((status, phase.into()))
}

#[cfg(feature = "python")]
pub(crate) use python::register;
// app-server/src/thread_status.rs presents approval before input. The
// lightweight XCAGI task exposes one attention reason, even on a stale wait.
#[cfg_attr(feature="python", pyo3::pyfunction(signature=(status, *, approval_status="", input_required=false)))]
pub fn attention_for_status(status: &str, approval_status: &str, input_required: bool) -> Text {
    match status {
        _ if approval_status == "pending" => "approval_required",
        "waiting_input" => "input_required",
        "waiting_user" if input_required => "input_required",
        "unknown" | "blocked" => "blocked",
        "failed" => "failed",
        "completed" => "result_unread",
        _ => "",
    }
}

#[cfg(any(feature = "python", test))]
fn verified_reply<R: Receipt>(meta: &R, reply: &R) -> Result<bool, R::Error> {
    let review = meta.field("runtime_goal_verification")?;
    Ok(meta.field("runtime_type")?.equals("xiaox")?
        && review.field("mode")?.equals("reply")?
        && match review.field("status")?.string() {
            Some("verified") => review.yes("accepted")?,
            Some("not_required") => meta.field("runtime_completion_basis")?.equals("receipts")?,
            _ => false,
        }
        && reply.yes("ok")?
        && reply.field("execution_state")?.equals("completed")?)
}

#[cfg(feature = "python")]
mod python {
    use super::RunData;
    use crate::{
        outcomes::{execution_wait_flags, step_approval},
        runtime_receipts::clarification,
    };
    use pyo3::{
        prelude::*,
        types::{PyDict, PyList},
    };
    type Obj<'py> = Bound<'py, PyAny>;
    impl RunData for Obj<'_> {
        fn entries(&self) -> PyResult<impl Iterator<Item = PyResult<Self>>> {
            self.try_iter()
        }
        fn nonempty_object(&self) -> bool {
            self.cast::<PyDict>().is_ok_and(|v| !v.is_empty())
        }
        fn item(&self, key: super::Text) -> PyResult<Self> {
            self.get_item(key)
        }
        fn delivery(&self) -> PyResult<String> {
            self.extract()
        }
    }

    #[pyfunction]
    fn resumed_run_status(run: &Obj<'_>) -> PyResult<super::Text> {
        super::resume(run)
    }

    #[pyfunction]
    fn control_transition<'py>(
        run: &Obj<'py>,
        cancel: bool,
        channel: &str,
    ) -> PyResult<super::Control<Obj<'py>>> {
        super::control(run, cancel, channel)
    }

    #[pyfunction]
    fn run_input_reason<'py>(
        run: &Obj<'py>,
        children: &Bound<'py, PyList>,
        outputs: &Obj<'py>,
        envelopes: &Obj<'py>,
        check_auth: bool,
    ) -> PyResult<super::Text> {
        super::input_reason(
            run,
            children.iter(),
            outputs,
            check_auth,
            clarification,
            |v| execution_wait_flags(&envelopes.call1((v,))?),
        )
    }
    #[pyfunction]
    fn run_approval_status<'py>(
        run: &Obj<'py>,
        children: &Bound<'py, PyList>,
        envelopes: &Obj<'py>,
        request: &Obj<'py>,
        digest: &Obj<'py>,
    ) -> PyResult<super::Text> {
        super::approval_status(
            run,
            children.iter(),
            clarification,
            |v| step_approval(&envelopes.call1((v,))?),
            |step, phase| request.call1((run, step, phase))?.is_truthy(),
            |v| digest.call1((v,)),
        )
    }
    #[pyfunction]
    fn run_projection<'py>(
        run: &Obj<'py>,
        children: &Obj<'py>,
        execution: &str,
        proof: &Obj<'py>,
        summary: &Obj<'py>,
        delivery: &Obj<'py>,
    ) -> PyResult<(super::Text, String)> {
        super::project(
            run,
            execution,
            |job, report| {
                let job = job
                    .cast_into::<PyDict>()
                    .unwrap_or_else(|_| PyDict::new(run.py()));
                proof.call1((run, children, job, report))?.is_truthy()
            },
            || summary.call1((run,)),
            || delivery.call1((run,)),
        )
    }
    #[pyfunction]
    fn task_outcome_uncertain<'py>(
        run: &Obj<'py>,
        results: &Obj<'py>,
        steps: &Bound<'py, pyo3::types::PyType>,
    ) -> PyResult<bool> {
        use crate::{
            context::View,
            envelopes::python_rows,
            history::{plan_history, result_history},
            outcomes::{assessment, Outcome, Receipt},
        };
        let status = run.getattr("status")?;
        if status.eq("unknown")? {
            return Ok(true);
        }
        let meta = run.getattr("metadata")?;
        let output = run.getattr("final_output")?;
        if !plan_history(&meta, false)?
            || !result_history(&meta, &output)?
            || meta.yes("reconciliation_required")?
            || meta
                .field("recovery")?
                .field("state")?
                .equals("manual_reconciliation_required")?
        {
            return Ok(true);
        }
        let complete = status.eq("completed")?;
        let reply = output.field("xiaox_result")?;
        // The summary of a verified read-only reply is not a write. Always
        // inspect original step receipts, even for such a reply.
        let primary = if complete && super::verified_reply(&meta, &reply)? {
            reply
        } else {
            results.call1((run,))?
        };
        let outputs = std::iter::once(Ok(primary)).chain(
            run.getattr("steps")?
                .try_iter()?
                .map(|row| row?.getattr("output")),
        );
        for row in outputs {
            let row = row?.cast_into::<PyDict>()?;
            if complete {
                let (error, reconcile) = assessment(&row, steps, true)?;
                if reconcile || !error.is_empty() {
                    return Ok(true);
                }
            } else if Outcome::scan(python_rows(&row, steps, false), false, true)?
                .project()
                .2
            {
                return Ok(true);
            }
        }
        Ok(false)
    }

    native_functions!(pub(crate) register;
        super::attention_for_status, task_outcome_uncertain, control_transition,
        resumed_run_status, run_approval_status, run_input_reason, run_projection,
    );
}

#[test]
fn delivery_needs_independent_proof() {
    let run = serde_json::json!({"status":"completed","metadata":{"runtime_goal_verification":{"status":"verified","accepted":true}}});
    let delivered = Value::from("delivered");
    let result = project(
        &&run,
        "completed",
        |_, _| Ok(false),
        || unreachable!(),
        || Ok(&delivered),
    )
    .unwrap();
    assert_eq!(result, ("inconclusive", "withheld".into()));
}

#[test]
fn control_preserves_wait_and_in_flight_receipts() {
    use serde_json::json;
    let mut run = json!({"metadata":{"admin_employee_key":"e","non_retryable":true},
       "status":"waiting_auth", "steps":[{"status":"running"}], "final_output":{}});
    let (wait, _, recovery, _, _) = control(&&run, false, "").unwrap();
    assert_eq!(
        (wait, recovery),
        (Some("waiting_auth"), Some("employee_call_in_flight"))
    );
    run["metadata"]["control"] = json!({"resume_status":wait});
    assert_eq!(resume(&&run).unwrap(), "waiting_auth");
    run["steps"] =
        json!([{"status":"completed","step_id":"a"},{"status":"pending"},{"status":"running"}]);
    let (wait, _, recovery, skip, done) = control(&&run, true, "").unwrap();
    assert_eq!((wait, recovery), (None, None));
    assert_eq!(skip, [&run["steps"][1]]);
    assert_eq!(done, [&run["steps"][0]["step_id"]]);
}

#[test]
fn reply_requires_a_positive_verdict_or_receipt_exemption() {
    use serde_json::json;
    let mut meta = json!({"runtime_type":"xiaox","runtime_goal_verification":{"mode":"reply","status":"verified","accepted":true}});
    let reply = json!({"ok":true,"execution_state":"completed"});
    assert!(verified_reply(&&meta, &&reply).unwrap());
    meta["runtime_goal_verification"]["accepted"] = json!(1);
    assert!(!verified_reply(&&meta, &&reply).unwrap());
    meta["runtime_goal_verification"]["status"] = json!("not_required");
    assert!(!verified_reply(&&meta, &&reply).unwrap());
    meta["runtime_completion_basis"] = json!("receipts");
    assert!(verified_reply(&&meta, &&reply).unwrap());
    assert_eq!(
        attention_for_status("waiting_input", "pending", true),
        "approval_required"
    );
}
