//! Like Codex FunctionCallOutputPayload, keep the transport success bit
//! separate from host evidence. Approval and input waits survive projection.
use crate::verification::{business_completion, Report};

pub type Authority = (&'static str, &'static str, &'static str);

/// Proof labels are derived solely from host-bound receipts or recorded events.
pub fn authority(source: &str, classification: &str, proof: &str) -> Authority {
    if source == "model" {
        return ("inference", "model_inference", "inferred");
    }
    let (trust, confidence, factual) = match proof {
        "verified" => ("independent_verification", "verified", true),
        "checked" => ("host_contract_checked", "reported", true),
        "receipt" => ("original_execution_receipt", "reported", source != "tool"),
        "event" => ("recorded_source_event", "reported", source != "tool"),
        _ => ("unverified", "unknown", false),
    };
    let kind = match classification {
        "fact" if factual => "fact",
        "inference" => "inference",
        _ => "unknown",
    };
    (kind, trust, confidence)
}

pub fn status<R: Report>(
    output: &R,
    report: &R,
    pending: &'static str,
    uncertain: bool,
    accepted: bool,
) -> Result<(&'static str, &'static str, bool), R::Error> {
    let wait = if pending.is_empty()
        && output.yes("requires_user_decision")?
        && output.marked("question")?
    {
        "waiting_input"
    } else {
        pending
    };
    if !wait.is_empty() {
        return Ok(("unknown", wait, false));
    }
    if uncertain || !accepted {
        return Ok(("unknown", "unknown", false));
    }
    if !output.yes("success")? {
        return Ok(("fact", "failed", false));
    }
    let effect = report.text("status", "verified")?
        && business_completion(report)?
        && report.field("checks")?.any(|check| {
            let evidence = check.field("evidence")?;
            Ok(evidence.yes("business_effect_verified")?
                || evidence.yes("business_execution_verified")?)
        })?;
    Ok(("fact", "completed", effect))
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::{
        envelopes::python_rows,
        outcomes::{Outcome, Receipt},
    };
    use pyo3::{
        prelude::*,
        types::{PyDict, PyType},
    };

    #[pyfunction]
    fn observation_authority(
        source: &str,
        classification: &str,
        proof: &str,
        body: &Bound<'_, PyDict>,
    ) -> PyResult<Authority> {
        let result = authority(source, classification, proof);
        if result.0 != "fact" && body.as_any().yes("success")? {
            body.set_item("reported_success", true)?;
            body.set_item("success", false)?;
            body.set_item("status", "unknown")?;
        }
        if result.1 != "independent_verification" {
            body.set_item("business_effect_verified", false)?;
        }
        Ok(result)
    }

    #[pyfunction]
    fn tool_observation<'p>(
        output: &Bound<'p, PyDict>,
        report: &Bound<'p, PyAny>,
        steps: &Bound<'p, PyType>,
        accepted: bool,
    ) -> PyResult<Bound<'p, PyDict>> {
        // Embedded executions may veto success, never impose their own wait.
        let scan = |include| Outcome::scan(python_rows(output, steps, include), !include, true);
        let pending = scan(false)?.project().1;
        let uncertain = scan(true)?.project().2;
        let (kind, state, effect) = status(output.as_any(), report, pending, uncertain, accepted)?;
        let fields = PyDict::new(output.py());
        fields.set_item("knowledge_kind", kind)?;
        fields.set_item("success", state == "completed")?;
        fields.set_item("status", state)?;
        fields.set_item("business_effect_verified", effect)?;
        fields.set_item(
            "recovery_action",
            if state == "unknown" {
                "read_original_receipt"
            } else {
                "none"
            },
        )?;
        let actions = if state == "completed" {
            vec![]
        } else {
            vec!["read_original_receipt", "independent_verification"]
        };
        fields.set_item("allowed_recovery_actions", actions)?;
        Ok(fields)
    }

    native_functions!(pub(crate) register; observation_authority, tool_observation);
}
