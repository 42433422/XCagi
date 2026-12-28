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
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(run_approval_status, m)?)?;
        m.add_function(wrap_pyfunction!(run_input_reason, m)?)?;
        m.add_function(wrap_pyfunction!(run_projection, m)?)
    }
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
