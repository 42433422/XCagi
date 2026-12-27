//! Codex thread_history.rs projects starts and completions onto one item.
//! XCAGI additionally binds each phase to its first authenticated receipt.
use crate::{ITEM_ENDS, TURN_ENDS};

/// Called for both live observations and persisted journal replay. The host
/// verifies identity before this decision and applies changes in its SQL CAS.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn receipt_transition(
    started: bool,
    kind: Option<&str>,
    turn: &str,
    current: &str,
    status: &str,
    digest: &str,
    prior: Option<&str>,
) -> &'static str {
    if let Some(first) = prior {
        // An evolving message draft is never evidence of delivery.
        return if first == digest || (started && kind == Some("agentMessage")) {
            "unchanged"
        } else {
            "conflict"
        };
    }
    if started && (ITEM_ENDS.contains(&current) || TURN_ENDS.contains(&turn)) {
        return "unchanged";
    }
    match crate::observation_status(kind.unwrap_or("turn"), started, Some(status)) {
        Some("inProgress") => "running",
        Some(terminal) => terminal,
        None => "conflict",
    }
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::verification::Row;
    use pyo3::{intern, prelude::*, types::PyDict};

    /// The host has authenticated this turn. A tool callback may have reached
    /// us before its native turn id, but only the same dispatch can claim it.
    #[pyfunction]
    fn project_native_receipt(
        fact: &Row<'_>,
        turn: &Row<'_>,
        target: &Row<'_>,
        ledger: &Row<'_>,
        attempt: &Row<'_>,
        metadata: &Row<'_>,
    ) -> PyResult<&'static str> {
        let py = fact.py();
        let method = dict_field!(fact, "method");
        let started = method.extract::<&str>()?.ends_with("/started");
        let phase = if started { "started" } else { "completed" };
        let previous = dict_field!(target, "state");
        let seen = dict_field!(target, "seen").cast_into::<PyDict>()?;
        let digest = dict_field!(fact, "receipt_digest");
        let status = dict_field!(fact, "status");
        let prior = seen.get_item(phase)?;
        let state = receipt_transition(
            started,
            fact.as_any()
                .get_item(intern!(py, "item_type"))?
                .extract()?,
            dict_field!(turn, "state").extract()?,
            previous.extract()?,
            status.extract()?,
            digest.extract()?,
            prior.as_ref().map(|v| v.extract()).transpose()?.flatten(),
        );
        if matches!(state, "unchanged" | "conflict") {
            return Ok(state);
        }
        let generation = dict_field!(turn, "generation");
        let host = dict_field!(turn, "host_attempt");
        if !attempt.is_empty() {
            let id = dict_field!(fact, "turn_id");
            attempt.set_item(intern!(py, "turn_id"), &id)?;
            if let Some(calls) = metadata.get_item(intern!(py, "calls"))? {
                let thread = dict_field!(fact, "thread_id");
                for (_, call) in calls.cast::<PyDict>()? {
                    let call = call.cast_into::<PyDict>()?;
                    if !dict_field!(&call, "turn_id").is_truthy()?
                        && dict_field!(&call, "generation").eq(&generation)?
                        && dict_field!(&call, "host_attempt").eq(&host)?
                        && dict_field!(&call, "thread_id").eq(&thread)?
                    {
                        call.set_item(intern!(py, "turn_id"), &id)?;
                    }
                }
            }
        }
        target.set_item(intern!(py, "state"), state)?;
        target.set_item(intern!(py, "native_status"), status)?;
        seen.set_item(phase, digest)?;
        if target.is(turn) && matches!(state, "failed" | "interrupted") {
            // Derived interruption must never fabricate a native item receipt.
            for (_, item) in dict_field!(turn, "items").cast::<PyDict>()? {
                if item.get_item(intern!(py, "state"))?.eq("running")? {
                    item.set_item(intern!(py, "state"), "interrupted")?;
                }
            }
        } else if dict_field!(turn, "state").eq("unknown")? {
            turn.set_item(intern!(py, "state"), "running")?;
        }
        let sequence = ledger.as_any().get_item(intern!(py, "sequence"))?.add(1)?;
        ledger.set_item(intern!(py, "sequence"), &sequence)?;
        fact.set_item(intern!(py, "sequence"), sequence)?;
        fact.set_item(intern!(py, "previous_status"), previous)?;
        fact.set_item(intern!(py, "next_status"), state)?;
        fact.set_item(intern!(py, "generation"), generation)?;
        fact.set_item(intern!(py, "host_attempt"), host)?;
        Ok(state)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(receipt_transition, m)?)?;
        m.add_function(wrap_pyfunction!(project_native_receipt, m)?)
    }
}

/// A terminal provider observation is final. A later accounting receipt may
/// complete its ledger, but it cannot describe another execution.
#[derive(Debug, PartialEq)]
pub enum Observation {
    Keep,
    VerifySettlement,
    Advance,
}

pub(crate) fn terminal_model_state(s: &str) -> bool {
    matches!(s, "completed" | "failed" | "cancelled")
}

pub fn model_observation(before: &str, after: &str) -> Observation {
    use terminal_model_state as terminal;
    match (before, after) {
        (a, b) if terminal(a) && terminal(b) => Observation::VerifySettlement,
        (a, _) if terminal(a) => Observation::Keep,
        ("unknown", b) if !terminal(b) => Observation::Keep,
        ("running", "pending") => Observation::Keep,
        _ => Observation::Advance,
    }
}

#[test]
fn durable_model_calls_do_not_reopen() {
    use Observation::*;
    for state in ["completed", "failed", "cancelled"] {
        assert_eq!(model_observation(state, "pending"), Keep);
        assert_eq!(model_observation(state, "completed"), VerifySettlement);
        assert_eq!(model_observation("unknown", state), Advance);
    }
    assert_eq!(model_observation("unknown", "running"), Keep);
    assert_eq!(model_observation("running", "pending"), Keep);
}
