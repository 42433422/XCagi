//! Codex tools/registry.rs gates post-tool hooks on the execution result.
//! XCAGI additionally reads back unsettled calls, without ever redispatching.
use super::{readback, Report};
use crate::dimensions::RunData;

type Text = &'static str;
pub const PENDING: Text = "employee_assignment_pending";
const UNKNOWN: Text = "inconclusive";

pub fn passed_assignment<R: Report>(
    metadata: &R,
    node_id: &R,
    check: &R,
) -> Result<bool, R::Error> {
    let source = check.field("source")?;
    source.hash_check()?;
    let assignment = match source.string() {
        Some("employee_assignment_run" | "native_employee_run" | "super_employee_run") => true,
        Some("canonical_employee_run") => {
            check
                .field("evidence")?
                .field("assignment_task_id")?
                .same(node_id)?
                && metadata
                    .field("plan")?
                    .field("metadata")?
                    .text("assignment_protocol", "employee.assignments.v1")?
        }
        _ => false,
    };
    Ok(assignment && check.text("status", "passed")?)
}

pub enum Verdict<R> {
    Evidence(R),
    Rejected(Text, Text, Option<R>),
    ContractOnly,
}
use Verdict::{ContractOnly, Evidence, Rejected};

/// Each observation is lazy. In particular, denied credentials cannot open
/// any read ports and a normal read cannot bypass the schema check.
pub struct Call<'a, R> {
    pub metadata: &'a R,
    pub node: &'a R,
    pub tool: &'a str,
    pub action: &'a str,
    pub output: &'a R,
    pub contract: &'a R,
}
impl<R: Report + RunData> Call<'_, R> {
    fn terminal_price(&self) -> Result<bool, R::Error> {
        let out = self.output;
        if self.tool != "catalog_products_v1"
            || !matches!(self.action, "append_price" | "correct_price")
            || !out.no("success")?
        {
            return Ok(false);
        }
        let outcome = out.field("outcome")?;
        let operation = out.field("operation_outcome")?;
        outcome.hash_check()?;
        operation.hash_check()?;
        Ok(matches!(
            (outcome.string(), operation.string()),
            (Some("historical_saved"), Some("saved"))
                | (Some("rejected_no_effect"), Some("rejected_no_effect"))
        ) && out.no("fresh_save")?
            && out.no("retryable")?)
    }

    fn admission_only(&self, report: &R) -> Result<bool, R::Error> {
        if report.text("status", "verified")? {
            if let Some(checks) = report.get("checks")? {
                for item in checks.entries()? {
                    let check = item?;
                    if passed_assignment(self.metadata, self.node, &check)? {
                        let proof = check.field("evidence")?;
                        if proof.text("scope", "task_admission")?
                            && proof.yes("admission_verified")?
                            && proof.no("business_effect_verified")?
                        {
                            return Ok(true);
                        }
                    }
                }
            }
        }
        Ok(false)
    }

    pub fn evaluate(
        &self,
        mut probe: impl FnMut(Text) -> Result<bool, R::Error>,
        read: impl FnOnce() -> Result<R, R::Error>,
        mark_pending: impl FnOnce(R) -> Result<R, R::Error>,
        files_match: impl FnOnce(&R) -> Result<bool, R::Error>,
    ) -> Result<Verdict<R>, R::Error> {
        let reject = |code| Rejected(UNKNOWN, code, None);
        if !probe("authorized")? {
            return Ok(reject("verification_credential_denied"));
        }
        let delivery = probe("delivery")?;
        let admission = probe("employee")?
            || (self.tool, self.action) == ("enterprise_cognition", "plan") && probe("plan")?;
        let pending = probe("pending")?;
        let out = self.output;
        let terminal = self.terminal_price()? && probe("settled")?;
        if !delivery
            && !probe("original")?
            && !pending
            && !terminal
            && (!out.yes("success")? || probe("error")? && !admission)
        {
            return Ok(Rejected("failed", "execution_receipt_not_successful", None));
        }
        let schema = self.contract.field("output_schema")?;
        if !self.contract.marked("tool_version")? || !schema.is_object() || !schema.truthy()? {
            return Ok(reject("verification_contract_unavailable"));
        }
        if !probe("schema")? {
            return Ok(Rejected(
                "failed",
                "verification_output_schema_mismatch",
                None,
            ));
        }
        let mut report = read()?;
        if self.admission_only(&report)? {
            report = mark_pending(report)?;
        }
        let policy = readback(&report)?;
        match policy {
            "verification_evidence_invalid" | "verification_evidence_missing" => Ok(reject(policy)),
            "verified" | "unavailable_verified" => {
                let checks = report.field("checks")?;
                if !files_match(&checks)? {
                    Ok(Rejected(
                        UNKNOWN,
                        "artifact_verification_incomplete",
                        Some(checks),
                    ))
                } else if delivery {
                    Ok(Rejected(
                        UNKNOWN,
                        "original_delivery_observed_execution_unsettled",
                        Some(checks),
                    ))
                } else if policy == "unavailable_verified" {
                    Ok(reject("verification_evidence_invalid"))
                } else {
                    Ok(Evidence(report))
                }
            }
            "contract_only"
                if self
                    .contract
                    .required("read_only")?
                    .map_or(Ok(false), |v| v.truthy())?
                    && !pending =>
            {
                if probe("files")? {
                    return Ok(reject("artifact_verifier_unavailable"));
                }
                match self.contract.field("result_semantics")?.string() {
                    Some("observation") if !probe("permitted")? => {
                        Ok(reject("result_read_permission_unavailable"))
                    }
                    Some("observation") if !probe("observation")? => {
                        Ok(Rejected("failed", "invalid_observation", None))
                    }
                    Some("factual") => Ok(reject("read_only_facts_unverified")),
                    _ => Ok(ContractOnly),
                }
            }
            _ => Ok(Evidence(report)),
        }
    }
}

#[cfg(feature = "python")]
pub(crate) use host::register;
#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::{
        prelude::*,
        types::{PyDict, PyList},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    type Dict<'p> = Bound<'p, PyDict>;
    #[pyfunction]
    fn verification_verdict<'p>(
        metadata: &Obj<'p>,
        node: &Obj<'p>,
        tool: &str,
        action: &str,
        output: &Obj<'p>,
        contract: &Obj<'p>,
        ports: &Dict<'p>,
    ) -> PyResult<Option<Dict<'p>>> {
        let call = Call {
            metadata,
            node,
            tool,
            action,
            output,
            contract,
        };
        let port = |name: Text| ports.as_any().get_item(name);
        let verdict = call.evaluate(
            |name| port(name)?.call0()?.is_truthy(),
            || port("read")?.call0(),
            |row| {
                let pending = row.cast::<PyDict>()?.copy()?;
                pending.set_item("status", UNKNOWN)?;
                pending.set_item("code", PENDING)?;
                Ok(pending.into_any())
            },
            |checks| port("files_match")?.call1((output, checks))?.is_truthy(),
        )?;
        let py = output.py();
        match verdict {
            Evidence(report) => Ok(Some(report.cast_into::<PyDict>()?)),
            Rejected(status, code, checks) => {
                let result = PyDict::new(py);
                result.set_item("status", status)?;
                result.set_item("code", code)?;
                result.set_item(
                    "checks",
                    checks.unwrap_or_else(|| PyList::empty(py).into_any()),
                )?;
                Ok(Some(result))
            }
            ContractOnly => Ok(None),
        }
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(verification_verdict, m)?)
    }
}

#[test]
fn credentials_gate_all_observations_and_assignment_is_not_completion() {
    use serde_json::json;
    let metadata = json!({"plan":{"metadata":{"assignment_protocol":"employee.assignments.v1"}}});
    let node = json!("job");
    let output = json!({"success":true});
    let contract = json!({"tool_version":"1","output_schema":{"type":"object"}});
    let call = Call {
        metadata: &&metadata,
        node: &&node,
        tool: "employee",
        action: "execute",
        output: &&output,
        contract: &&contract,
    };
    let blocked = call
        .evaluate(
            |port| {
                assert_eq!(port, "authorized");
                Ok(false)
            },
            || unreachable!(),
            |_| unreachable!(),
            |_| unreachable!(),
        )
        .unwrap();
    assert!(matches!(
        blocked,
        Rejected(UNKNOWN, "verification_credential_denied", None)
    ));

    let raw = json!({"status":"verified","code":"ok","checks":[{
        "source":"canonical_employee_run","check_id":"employee","status":"passed",
        "evidence":{"assignment_task_id":"job","scope":"task_admission",
        "admission_verified":true,"business_effect_verified":false}
    }]});
    let mut held = raw.clone();
    held["status"] = json!(UNKNOWN);
    held["code"] = json!(PENDING);
    let evidence = call
        .evaluate(
            |port| Ok(matches!(port, "authorized" | "employee" | "schema")),
            || Ok(&raw),
            |_| Ok(&held),
            |_| unreachable!(),
        )
        .unwrap();
    assert!(matches!(evidence,Evidence(row) if row["code"]==PENDING));
    assert!(!passed_assignment(&&metadata, &&json!("other"), &&raw["checks"][0]).unwrap());
}
