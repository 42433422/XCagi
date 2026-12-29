//! Codex registry.rs ties the accepted result to the original invocation.
//! XCAGI also binds each attempt, scope, immutable receipt and readback.
//! Digests use the host's existing canonical JSON codec, including its errors.
use super::PROTOCOL;
use crate::{
    outcomes::Receipt,
    plan::{required, Record},
};

pub struct Binding<'a, R, H> {
    pub call: &'a R,
    pub contract: &'a R,
    pub digest: H,
}

impl<R: Record + Receipt, H: Fn(&R, Option<&'static str>) -> Result<R, R::Error>>
    Binding<'_, R, H>
{
    fn stamped(&self, row: &R, key: &'static str) -> Result<bool, R::Error> {
        row.field(key)?.same(&(self.digest)(row, Some(key))?)
    }
    fn header(&self) -> Result<bool, R::Error> {
        let c = self.contract;
        Ok(c.is_object()
            && c.field("protocol")?.equals(PROTOCOL)?
            && self.stamped(c, "contract_sha256")?
            && c.field("call_id")?.same(&required!(self.call, "call_id"))?
            && c.field("step_id")?.same(&required!(self.call, "step_id"))?
            && c.field("input_sha256")?
                .same(&(self.digest)(&required!(self.call, "params"), None)?)?)
    }
    fn output(&self) -> Result<bool, R::Error> {
        required!(self.call, "metadata")
            .field("verification_output_sha256")?
            .same(&(self.digest)(&required!(self.call, "output"), None)?)
    }
    /// The successor has no execution result yet. Never treat it as a receipt.
    pub fn live(
        &self,
        step: &R,
        scope: impl FnOnce() -> Result<R, R::Error>,
        attempt: impl FnOnce() -> Result<R, R::Error>,
        successor: bool,
    ) -> Result<bool, R::Error> {
        let c = self.contract;
        if !self.header()? || !c.field("scope")?.same(&scope()?)? {
            return Ok(false);
        }
        for name in ["step_id", "node_id", "tool_id", "action"] {
            let value = required!(self.call, name);
            if !c.field(name)?.same(&value)?
                || (!successor && !required!(step, name).same(&value)?)
            {
                return Ok(false);
            }
        }
        if !c.field("attempt")?.same(&attempt()?)? {
            return Ok(false);
        }
        if successor {
            let report = required!(self.call, "metadata").field("verification")?;
            return Ok(report.is_object()
                && report.field("protocol")?.equals(PROTOCOL)?
                && report
                    .field("call_id")?
                    .same(&required!(self.call, "call_id"))?
                && report.field("status")?.equals("pending")?
                && report.field("accepted")?.is_false()
                && report.field("code")?.equals("awaiting_execution_receipt")?
                && report
                    .field("checks")?
                    .list()
                    .is_some_and(|mut rows| rows.next().is_none()));
        }
        Ok(
            required!(self.call, "params").same(&required!(step, "params"))?
                && required!(step, "output").same(&required!(self.call, "output"))?
                && self.output()?,
        )
    }
    /// Same report envelope on initial acceptance and on ordinary durable saves.
    /// Only live acceptance checks artifact evidence, saves require a separate proof.
    pub fn reported(
        &self,
        report: &R,
        files: impl FnOnce(&R, &R) -> Result<bool, R::Error>,
    ) -> Result<bool, R::Error> {
        let c = self.contract;
        if !report.is_object() || !report.field("protocol")?.equals(PROTOCOL)? {
            return Ok(false);
        }
        for key in ["call_id", "step_id", "scope", "contract_sha256"] {
            if !report.field(key)?.same(&c.field(key)?)? {
                return Ok(false);
            }
        }
        let checks = report.field("checks")?;
        Ok(report
            .field("output_sha256")?
            .same(&required!(self.call, "metadata").field("verification_output_sha256")?)?
            && report
                .field("evidence_sha256")?
                .same(&(self.digest)(&checks, None)?)?
            && files(&required!(self.call, "output"), &checks)?
            && self.stamped(report, "report_sha256")?)
    }
    pub fn observation(&self, report: &R) -> Result<bool, R::Error> {
        Ok(self.header()? && self.output()? && self.reported(report, |_, _| Ok(true))?)
    }
}

#[cfg(feature = "python")]
pub(crate) use host::register;
#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::{
        context::View,
        envelopes::python_rows,
        outcomes::Outcome,
        plan::same_fields,
        verification::{child, flag, text, Row},
    };
    use pyo3::{
        prelude::*,
        types::{PyDict, PyList, PyString, PyType},
    };
    type Obj<'p> = Bound<'p, PyAny>;

    fn hash<'p>(
        codec: &Obj<'p>,
        value: &Obj<'p>,
        exclude: Option<&'static str>,
    ) -> PyResult<Obj<'p>> {
        if let Some(field) = exclude {
            let copy = value.cast::<PyDict>()?.copy()?;
            if copy.contains(field)? {
                copy.del_item(field)?;
            }
            codec.call1((copy,))
        } else {
            codec.call1((value,))
        }
    }

    #[pyfunction]
    fn verification_observation<'p>(
        call: &Obj<'p>,
        contract: &Obj<'p>,
        report: &Obj<'p>,
        codec: &Obj<'p>,
    ) -> PyResult<bool> {
        Binding {
            call,
            contract,
            digest: |v: &Obj<'p>, key| hash(codec, v, key),
        }
        .observation(report)
    }

    #[pyfunction]
    #[pyo3(signature=(step,call,contract,scope,codec,*,files=None,successor=false))]
    fn verification_binding<'p>(
        step: &Obj<'p>,
        call: &Obj<'p>,
        contract: &Obj<'p>,
        scope: (Obj<'p>, Obj<'p>),
        codec: &Obj<'p>,
        files: Option<&Obj<'p>>,
        successor: bool,
    ) -> PyResult<bool> {
        let meta = call.getattr("metadata")?;
        let report = meta.field("verification")?;
        if files.is_some()
            && (!matches!(
                report.field("status")?.string(),
                Some("verified" | "not_required")
            ) || !report.field("accepted")?.is_true())
        {
            return Ok(false);
        }
        let proof = Binding {
            call,
            contract,
            digest: |v: &Obj<'p>, key| hash(codec, v, key),
        };
        let attempt = || {
            if successor {
                return step.getattr("attempt_count");
            }
            let count = meta.field("attempt_count")?;
            let n = if count.is_truthy()? {
                count
            } else {
                step.getattr("attempt_count")?
            };
            call.py().get_type::<pyo3::types::PyInt>().call1((n,))
        };
        if !proof.live(
            step,
            || {
                Ok(
                    super::super::capture::verification_contract_scope(&scope.0, &scope.1, codec)?
                        .into_any(),
                )
            },
            attempt,
            successor,
        )? {
            return Ok(false);
        }
        match files {
            None => Ok(true),
            Some(check) => proof.reported(&report, |output, checks| {
                let list = if checks.is_truthy()? {
                    checks.clone()
                } else {
                    PyList::empty(call.py()).into_any()
                };
                check.call1((output, list))?.is_truthy()
            }),
        }
    }
    // Admission proves that the original child exists, never that its effect completed.
    #[pyfunction]
    fn plan_admission_receipt(output: &Row<'_>) -> PyResult<bool> {
        let Some(data) = child(output, "data")? else {
            return Ok(false);
        };
        let status = data.as_any().field("status")?;
        let state = match status.string() {
            Some("waiting_user") => "waiting_approval",
            Some(s @ ("queued" | "planning" | "running" | "retrying" | "completed")) => s,
            _ => return Ok(false),
        };
        let ids = [
            "protocol",
            "task_id",
            "turn_id",
            "conversation_id",
            "run_id",
        ];
        Ok(flag(output, "success", true)?
            && flag(output, "pending_approval", state == "waiting_approval")?
            && text(output, "execution_state", state)?
            && output.len() == 4 + usize::from(output.contains("message")?)
            && data.iter().all(|(key, _)| match key.string() {
                Some("status" | "attempt") => true,
                Some(id) => ids.contains(&id),
                None => false,
            }))
    }

    const STEP: &[&str] = &["step_id", "node_id", "tool_id", "action", "params"];
    type Proof<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>);

    #[pyfunction(signature=(original,step,proof=None))]
    fn admission_invocation<'p>(
        original: &Obj<'p>,
        step: &Obj<'p>,
        proof: Option<Proof<'p>>,
    ) -> PyResult<bool> {
        if !same_fields(original, step, STEP)? {
            return Ok(false);
        }
        let Some((saved, call, output, codec)) = proof else {
            return Ok(true);
        };
        let a = saved.getattr("metadata")?;
        let b = call.getattr("metadata")?;
        let digest = codec.call1((&output,))?;
        Ok(same_fields(&saved, &call, STEP)?
            && same_fields(&saved, &call, &["call_id", "output", "status"])?
            && original.getattr("output")?.eq(saved.getattr("output")?)?
            && saved.getattr("output")?.eq(output)?
            && a.marked("verification_contract")?
            && a.field("verification_contract")?
                .eq(b.field("verification_contract")?)?
            && a.field("verification_output_sha256")?.eq(&digest)?
            && b.field("verification_output_sha256")?.eq(digest)?)
    }

    const WAIT: [&str; 6] = [
        "queued", "planning", "running", "retrying", "pending", "accepted",
    ];

    // Like Codex multi_agents/wait, bind a live status to the selected receiver.
    // The XCAGI host accepts only one unambiguous employee run across all envelopes.
    #[pyfunction]
    fn employee_delegation_id<'p>(
        output: &Row<'p>,
        steps: &Bound<'p, PyType>,
    ) -> PyResult<Option<Bound<'p, PyString>>> {
        let mut id: Option<Bound<'p, PyString>> = None;
        let mut invalid = false;
        let rows = python_rows(output, steps, false).map(|row| {
            let row = row?;
            invalid |= row.marked("error")?;
            let run = row.field("agent_run_id")?;
            if !invalid && run.is_truthy()? {
                let value = run.str()?;
                invalid = value
                    .as_any()
                    .ne(&*id.get_or_insert_with(|| value.clone()))?;
            }
            Ok(row)
        });
        let (_, pending, _, _) = Outcome::scan(rows, true, true)?.project();
        Ok(id.filter(|_| !invalid && WAIT.contains(&pending)))
    }

    #[pyfunction]
    fn employee_delegation_bound<'p>(
        parent: &Obj<'p>,
        child: &Obj<'p>,
        step: &Obj<'p>,
        task: &Obj<'p>,
    ) -> PyResult<bool> {
        let meta = parent.getattr("metadata")?;
        let runtime = child.getattr("metadata")?.field("runtime_context")?;
        let steps = parent.getattr("steps")?;
        let calls = parent.getattr("tool_calls")?;
        if steps.len()? != 1 || calls.len()? != 1 {
            return Ok(false);
        }
        let saved = steps.get_item(0)?;
        let employee = meta.field("admin_employee_id")?;
        let params = step.getattr("params")?;
        let parent_id = parent.getattr("run_id")?;
        Ok(meta.marked("admin_employee_key")?
            && child.getattr("run_id")?.ne(&parent_id)?
            && runtime.field("parent_run_id")?.eq(parent_id)?
            && meta.field("task_context")?.field("task_id")?.eq(task)?
            && same_fields(&saved, step, &["tool_id", "action", "params"])?
            && same_fields(&saved, &calls.get_item(0)?, STEP)?
            && params.field("employee_id")?.eq(&employee)?
            && runtime.field("parent_task_id")?.eq(task)?
            && runtime.field("employee_id")?.eq(employee)?)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("VERIFICATION_PROTOCOL", PROTOCOL)?;
        m.add("DELEGATION_WAIT", pyo3::types::PyTuple::new(m.py(), WAIT)?)?;
        m.add_function(wrap_pyfunction!(plan_admission_receipt, m)?)?;
        m.add_function(wrap_pyfunction!(admission_invocation, m)?)?;
        m.add_function(wrap_pyfunction!(employee_delegation_id, m)?)?;
        m.add_function(wrap_pyfunction!(employee_delegation_bound, m)?)?;
        m.add_function(wrap_pyfunction!(verification_binding, m)?)?;
        m.add_function(wrap_pyfunction!(verification_observation, m)?)
    }
}

#[test]
fn readback_is_bound_to_one_execution_and_one_scope() {
    use serde_json::{json, Value};
    let scope = json!({"tenant_id":"t"});
    let call = json!({"step_id":"s","node_id":"n","call_id":"a","tool_id":"sales","action":"read",
        "params":{},"output":{"success":true},"metadata":{"verification_output_sha256":"output"}});
    let contract = json!({"protocol":PROTOCOL,"step_id":"s","node_id":"n","call_id":"a","tool_id":"sales","action":"read",
        "scope":scope,"attempt":2,"contract_sha256":"contract","input_sha256":"input"});
    let report = json!({"protocol":PROTOCOL,"step_id":"s","call_id":"a","scope":scope,"checks":[],
        "contract_sha256":"contract","output_sha256":"output","evidence_sha256":"checks","report_sha256":"report"});
    let receipts = json!(["contract", "report", "input", "output", "checks"]);
    let digest = |v: &&Value, key| {
        Ok(&receipts[match key {
            Some("contract_sha256") => 0,
            Some("report_sha256") => 1,
            _ if v.is_array() => 4,
            _ if v.get("success").is_some() => 3,
            _ => 2,
        }])
    };
    let link = Binding {
        call: &&call,
        contract: &&contract,
        digest,
    };
    assert!(link
        .live(&&call, || Ok(&scope), || Ok(&contract["attempt"]), false)
        .unwrap());
    assert!(!link
        .live(&&call, || Ok(&Value::Null), || unreachable!(), false)
        .unwrap());
    assert!(link.observation(&&report).unwrap());
    assert!(!link.reported(&&report, |_, _| Ok(false)).unwrap());
    let mut changed = report.clone();
    changed["call_id"] = json!("another");
    assert!(!link.observation(&&changed).unwrap());
}
