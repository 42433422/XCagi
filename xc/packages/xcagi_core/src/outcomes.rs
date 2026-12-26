//! Codex v2 ThreadActiveFlag separates approval from input. XCAGI also
//! distinguishes credential waits and unresolved effects across child receipts.
const WAIT: [(&str, &[&str]); 4] = [
    (
        "authorization",
        &[
            "waiting_auth",
            "waiting_authorization",
            "awaiting_auth",
            "requires_token",
        ],
    ),
    (
        "approval",
        &["waiting_approval", "awaiting_approval", "pending_approval"],
    ),
    (
        "input",
        &["waiting_input", "waiting_user", "awaiting_input"],
    ),
    ("paused", &["paused"]),
];
const ACTIVE: [&str; 8] = [
    "blocked",
    "retrying",
    "running",
    "processing",
    "planning",
    "queued",
    "pending",
    "accepted",
];
const UNKNOWN: [&str; 6] = [
    "unknown",
    "interrupted",
    "partial",
    "partial_success",
    "timeout",
    "timed_out",
];

/// Map normalized execution labels only. Unrecognized business labels survive.
pub fn canonical_state(value: &str) -> &str {
    match value {
        "success" | "succeeded" | "done" | "ok" => "completed",
        "failure" | "fail" | "error" => "failed",
        "denied" => "rejected",
        "aborted" => "cancelled",
        "outcome_unknown" => "unknown",
        "in_progress" | "inflight" => "running",
        "approval_required" => "waiting_approval",
        "authorization_required" => "waiting_auth",
        "needs_user_input" | "waiting" => "waiting_user",
        "partial_failure" => "partial",
        other => other,
    }
}

#[derive(Default)]
pub struct Outcome {
    waits: [bool; WAIT.len()],
    active: [bool; ACTIVE.len()],
    unknown: bool,
    accepted: bool,
    effect: Option<&'static str>,
}

impl Outcome {
    pub fn observe(&mut self, value: &str) {
        let state = canonical_state(value);
        self.unknown |= UNKNOWN.contains(&state);
        if let Some(i) = WAIT.iter().position(|(_, states)| states.contains(&state)) {
            self.waits[i] = true;
        }
        if let Some(i) = ACTIVE.iter().position(|s| *s == state) {
            self.active[i] = true;
        }
    }

    /// Preserve the first explicitly acknowledged effect awaiting independent
    /// readback, even when the enclosing workflow is blocked.
    pub fn acknowledge(&mut self, raw: &str) {
        if self.effect.is_none() {
            self.effect = ["pending", "accepted", "queued", "running", "processing"]
                .into_iter()
                .find(|v| *v == raw);
        }
    }

    pub fn project(&self) -> (&'static str, &'static str, bool, bool) {
        let wait = self.waits.iter().position(|x| *x).map(|i| WAIT[i]);
        let active = self.active.iter().position(|x| *x).map(|i| ACTIVE[i]);
        let pending = if self.unknown {
            "unknown"
        } else if let Some((_, states)) = wait {
            states[0]
        } else {
            self.effect
                .or(active)
                .unwrap_or(if self.accepted { "queued" } else { "" })
        };
        let reconcile = self.unknown || (wait.is_none() && (active.is_some() || self.accepted));
        (wait.map_or("", |w| w.0), pending, self.unknown, reconcile)
    }
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBool, PyDict, PyFrozenSet, PySet},
    };

    // Python owns dictionary traversal rules and business evidence. Inspect
    // only its authenticated envelopes, preserving str(value).strip().lower().
    fn visit(
        row: &Bound<'_, PyDict>,
        verdict: bool,
        states: Option<&Bound<'_, PySet>>,
        mut facts: Option<&mut Outcome>,
    ) -> PyResult<bool> {
        let py = row.py();
        let mut completed = false;
        let keys = [
            intern!(py, "state"),
            intern!(py, "status"),
            intern!(py, "outcome"),
            intern!(py, "execution_state"),
            intern!(py, "execution_status"),
            intern!(py, "agent_status"),
            intern!(py, "run_status"),
            intern!(py, "execution_outcome"),
            intern!(py, "exit_status"),
            intern!(py, "verdict"),
        ];
        for key in &keys[..if verdict { 10 } else { 9 }] {
            let Some(value) = row.get_item(key)? else {
                continue;
            };
            if !value.is_truthy()? {
                continue;
            }
            let text = value
                .str()?
                .call_method0(intern!(py, "strip"))?
                .call_method0(intern!(py, "lower"))?;
            if !text.is_truthy()? {
                continue;
            }
            if let Ok(label) = text.extract::<&str>() {
                if let Some(states) = states {
                    states.add(canonical_state(label))?;
                }
                if let Some(facts) = facts.as_deref_mut() {
                    facts.observe(label);
                }
                completed |= canonical_state(label) == "completed";
            } else if let Some(states) = states {
                states.add(text)?;
            }
        }
        Ok(completed)
    }

    #[pyfunction(signature=(data, *, include_verdict=false))]
    fn execution_result_states<'py>(
        data: &Bound<'py, PyDict>,
        include_verdict: bool,
    ) -> PyResult<Bound<'py, PySet>> {
        let labels = PySet::empty(data.py())?;
        visit(data, include_verdict, Some(&labels), None)?;
        Ok(labels)
    }

    #[pyfunction(signature = (rows, *, check_pending=false, stop_on_unknown=false))]
    fn execution_outcome(
        rows: &Bound<'_, PyAny>,
        check_pending: bool,
        stop_on_unknown: bool,
    ) -> PyResult<(&'static str, &'static str, bool, bool)> {
        let py = rows.py();
        let mut facts = Outcome::default();
        let mut pending_error = None;
        for row in rows.try_iter()? {
            let row = row?.cast_into::<PyDict>()?;
            let completed = visit(&row, false, None, Some(&mut facts))?;
            macro_rules! flag {
                ($key:literal) => {
                    row.get_item(intern!(py, $key))?
                        .map(|v| v.is_truthy())
                        .transpose()?
                        .unwrap_or(false)
                };
                ($key:literal, $expected:expr) => {
                    row.get_item(intern!(py, $key))?
                        .is_some_and(|v| v.is(PyBool::new(py, $expected)))
                };
            }
            facts.unknown |= flag!("reconciliation_required")
                || flag!("requires_reconciliation")
                || flag!("outcome_unknown", true);
            if stop_on_unknown && facts.unknown {
                break;
            }
            facts.waits[0] |= flag!("requires_token");
            facts.waits[1] |= flag!("pending_approval");
            facts.waits[2] |= flag!("needs_user_input");
            facts.accepted |=
                !completed && (flag!("execution_accepted", true) || flag!("accepted", true));
            if facts.effect.is_some() || pending_error.is_some() {
                continue;
            }
            if let Some(report) = row
                .get_item(intern!(py, "verification"))?
                .and_then(|r| r.cast_into::<PyDict>().ok())
            {
                if report.get_item("protocol")?.is_some_and(|v| {
                    v.extract::<&str>().ok() == Some("xcagi.result-verification.v1")
                }) && report
                    .get_item("accepted")?
                    .is_some_and(|v| v.is(PyBool::new(py, false)))
                {
                    if let Some(state) = row.get_item(intern!(py, "execution_state"))? {
                        if let Ok(label) = state.extract::<&str>() {
                            facts.acknowledge(label);
                        } else if check_pending {
                            // Python checks membership in a set only after resolving unknowns and waits.
                            pending_error = state.hash().err();
                        }
                    }
                }
            }
        }
        let result = facts.project();
        if !facts.unknown && result.0.is_empty() {
            if let Some(err) = pending_error {
                return Err(err);
            }
        }
        Ok(result)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        let states = WAIT
            .iter()
            .flat_map(|w| w.1.iter().copied())
            .chain(ACTIVE)
            .chain(UNKNOWN)
            .chain(["failed", "cancelled", "canceled", "rejected", "expired"]);
        m.add("UNFINISHED_STATES", PyFrozenSet::new(m.py(), states)?)?;
        m.add_function(wrap_pyfunction!(execution_result_states, m)?)?;
        m.add_function(wrap_pyfunction!(execution_outcome, m)?)
    }
}

#[test]
fn uncertainty_survives_known_waits() {
    let mut facts = Outcome::default();
    facts.observe("in_progress");
    facts.observe("waiting");
    assert_eq!(facts.project(), ("input", "waiting_input", false, false));
    facts.observe("approval_required");
    facts.observe("partial_failure");
    assert_eq!(facts.project(), ("approval", "unknown", true, true));
}
