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
    pub(crate) cancelled: bool,
    pub(crate) rejected_receipt: bool,
    accepted: bool,
    effect: Option<&'static str>,
}

impl Outcome {
    pub fn observe(&mut self, value: &str) {
        self.observe_state(canonical_state(value));
    }

    fn observe_state(&mut self, state: &str) {
        self.rejected_receipt |= matches!(state, "failed" | "rejected" | "cancelled" | "expired");
        self.cancelled |= matches!(state, "cancelled" | "canceled" | "rejected" | "expired");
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
pub(crate) use python::{
    execution_outcome, execution_phase, execution_wait_flags, finish_outcome, legacy_rejection,
    message, register, result_error, scan, step_approval, visit,
};

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBool, PyDict, PyFrozenSet, PySet},
    };

    // Preserve Python str(value).strip().lower() on protocol envelopes only.
    pub(crate) fn visit(
        row: &Bound<'_, PyDict>,
        verdict: bool,
        states: Option<&Bound<'_, PySet>>,
        mut observe: impl FnMut(&str),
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
                let state = canonical_state(label);
                if let Some(states) = states {
                    states.add(state)?;
                }
                observe(state);
                completed |= state == "completed";
            } else {
                // A malformed label cannot serve as affirmative no-effect proof.
                observe("");
                if let Some(states) = states {
                    states.add(text)?;
                }
            }
        }
        Ok(completed)
    }

    macro_rules! flag {
        ($row:ident,$key:literal) => {
            $row.get_item(intern!($row.py(), $key))?
                .map(|v| v.is_truthy())
                .transpose()?
                .unwrap_or(false)
        };
        ($row:ident,$key:literal, $expected:expr) => {
            $row.get_item(intern!($row.py(), $key))?
                .is_some_and(|v| v.is(PyBool::new($row.py(), $expected)))
        };
    }

    /// Executor facts exclude verdicts. Lower ranks take precedence across
    /// the original tool result and its nested execution envelopes.
    #[pyfunction]
    pub(crate) fn execution_phase(
        rows: &Bound<'_, PyAny>,
        running: bool,
    ) -> PyResult<&'static str> {
        let mut best = (u8::MAX, if running { "running" } else { "unknown" });
        for (index, row) in rows.try_iter()?.enumerate() {
            let row = row?.cast_into::<PyDict>()?;
            let completed = visit(&row, false, None, |s| {
                best = best.min(match s {
                    "unknown" | "interrupted" | "timeout" | "timed_out" => (0, "unknown"),
                    "partial" | "partial_success" => (1, "partial"),
                    s if WAIT[1].1.contains(&s) => (2, "not_started"),
                    "waiting_user" | "waiting_input" | "waiting_auth" => (3, "waiting"),
                    "running" | "processing" | "accepted" | "submitted" | "retrying"
                    | "pending" => (4, "running"),
                    "queued" | "planning" => (5, "queued"),
                    "paused" => (6, "paused"),
                    "not_started" | "rejected" | "expired" => (7, "not_started"),
                    "cancelled" | "canceled" => (8, "cancelled"),
                    "failed" => (9, "failed"),
                    "blocked" => (10, "unknown"),
                    "completed" => (13, "completed"),
                    _ => return,
                });
            })?;
            if flag!(row, "outcome_unknown")
                || flag!(row, "requires_reconciliation")
                || flag!(row, "reconciliation_required")
            {
                best = (0, "unknown");
                continue;
            }
            let failed = !completed && (flag!(row, "success", false) || flag!(row, "ok", false));
            let accepted = !completed
                && (flag!(row, "execution_accepted", true) || flag!(row, "accepted", true));
            best = best.min(match () {
                _ if flag!(row, "pending_approval") => (2, "not_started"),
                _ if flag!(row, "needs_user_input") => (3, "waiting"),
                _ if flag!(row, "execution_started", false) => (7, "not_started"),
                _ if index > 0 && failed => (11, "failed"),
                _ if accepted => (12, "queued"),
                _ if index > 0 => continue,
                _ if flag!(row, "success", true) || flag!(row, "ok", true) => (13, "completed"),
                _ if failed => (14, "failed"),
                _ => continue,
            });
        }
        Ok(best.1)
    }

    fn wait_flags(row: &Bound<'_, PyDict>, facts: &mut Outcome) -> PyResult<()> {
        facts.waits[0] |= flag!(row, "requires_token");
        facts.waits[1] |= flag!(row, "pending_approval");
        facts.waits[2] |= flag!(row, "needs_user_input");
        Ok(())
    }

    // Trace priority differs from execution phase: a timed-out call failed,
    // while an interruption blocks further dispatch until reconciliation.
    #[pyfunction]
    fn trace_status(rows: &Bound<'_, PyAny>) -> PyResult<&'static str> {
        let mut best = (u8::MAX, "");
        let mut facts = Outcome::default();
        for row in rows.try_iter()? {
            let row = row?.cast_into::<PyDict>()?;
            visit(&row, false, None, |s| {
                facts.observe_state(s);
                best = best.min(match s {
                    "unknown" | "interrupted" | "partial" | "partial_success" => (0, "blocked"),
                    "cancelled" | "canceled" => (1, "cancelled"),
                    "rejected" | "expired" => (2, "rejected"),
                    "blocked" => (3, "blocked"),
                    "failed" | "timeout" | "timed_out" => (4, "failed"),
                    "queued" => (5, "queued"),
                    "planning" => (6, "planning"),
                    "retrying" => (7, "retrying"),
                    "pending" | "accepted" | "running" | "processing" => (8, "running"),
                    _ => return,
                });
            })?;
            if best.0 == 0
                || flag!(row, "requires_reconciliation")
                || flag!(row, "reconciliation_required")
            {
                return Ok("blocked");
            }
            wait_flags(&row, &mut facts)?;
        }
        Ok(match facts.project().0 {
            "" => best.1,
            "paused" => "paused",
            _ => "waiting_user",
        })
    }

    // ThreadActiveFlag distinguishes pending input from approval. XCAGI also
    // requires the host to check a preview against the actual step and call.
    #[pyfunction]
    pub(crate) fn step_approval(rows: &Bound<'_, PyAny>) -> PyResult<&'static str> {
        let (mut decision, mut pending) = (false, false);
        for row in rows.try_iter()? {
            let row = row?.cast_into::<PyDict>()?;
            if flag!(row, "needs_user_input") || flag!(row, "requires_token") {
                return Ok("input");
            }
            decision |= flag!(row, "requires_user_decision", true);
            pending |= flag!(row, "pending_approval");
            if !decision && !pending {
                visit(&row, false, None, |s| pending |= WAIT[1].1.contains(&s))?;
            }
        }
        Ok(if decision {
            "preview"
        } else if pending {
            "pending"
        } else {
            ""
        })
    }

    #[pyfunction]
    pub(crate) fn execution_wait_flags(rows: &Bound<'_, PyAny>) -> PyResult<(bool, bool)> {
        let (mut auth, mut input) = (false, false);
        for item in rows.try_iter()? {
            let row = item?.cast_into::<PyDict>()?;
            visit(&row, false, None, |s| {
                auth |= WAIT[0].1.contains(&s);
                input |= matches!(s, "waiting_input" | "awaiting_input");
            })?;
            auth |= flag!(row, "requires_token");
            input |= flag!(row, "needs_user_input", true);
        }
        Ok((auth, input))
    }

    #[pyfunction(signature=(data, *, include_verdict=false))]
    fn execution_result_states<'py>(
        data: &Bound<'py, PyDict>,
        include_verdict: bool,
    ) -> PyResult<Bound<'py, PySet>> {
        let labels = PySet::empty(data.py())?;
        visit(data, include_verdict, Some(&labels), |_| {})?;
        Ok(labels)
    }

    #[pyfunction(signature = (rows, *, check_pending=false, stop_on_unknown=false))]
    pub(crate) fn execution_outcome(
        rows: &Bound<'_, PyAny>,
        check_pending: bool,
        stop_on_unknown: bool,
    ) -> PyResult<(&'static str, &'static str, bool, bool)> {
        let (facts, pending_error) = scan(rows, check_pending, stop_on_unknown)?;
        finish_outcome(&facts, pending_error)
    }

    pub(crate) fn finish_outcome(
        facts: &Outcome,
        pending_error: Option<PyErr>,
    ) -> PyResult<(&'static str, &'static str, bool, bool)> {
        let result = facts.project();
        if !facts.unknown && result.0.is_empty() {
            if let Some(err) = pending_error {
                return Err(err);
            }
        }
        Ok(result)
    }

    pub(crate) fn scan(
        rows: &Bound<'_, PyAny>,
        check_pending: bool,
        stop_on_unknown: bool,
    ) -> PyResult<(Outcome, Option<PyErr>)> {
        let py = rows.py();
        let mut facts = Outcome::default();
        let mut pending_error = None;
        for row in rows.try_iter()? {
            let row = row?.cast_into::<PyDict>()?;
            let completed = visit(&row, false, None, |state| facts.observe_state(state))?;
            facts.unknown |= flag!(row, "reconciliation_required")
                || flag!(row, "requires_reconciliation")
                || flag!(row, "outcome_unknown", true);
            if stop_on_unknown && facts.unknown {
                break;
            }
            wait_flags(&row, &mut facts)?;
            facts.accepted |= !completed
                && (flag!(row, "execution_accepted", true) || flag!(row, "accepted", true));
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
        Ok((facts, pending_error))
    }

    fn unfinished() -> impl Iterator<Item = &'static str> {
        WAIT.iter()
            .flat_map(|w| w.1.iter().copied())
            .chain(ACTIVE)
            .chain(UNKNOWN)
            .chain(["failed", "cancelled", "canceled", "rejected", "expired"])
    }

    pub(crate) fn message(
        row: &Bound<'_, PyDict>,
        keys: &[&str],
        default: &str,
    ) -> PyResult<String> {
        for key in keys {
            if let Some(value) = row.get_item(key)? {
                if value.is_truthy()? {
                    return value.str()?.extract();
                }
            }
        }
        Ok(default.into())
    }

    // Preserve first explicit negative check. A bare failure flag is weaker
    // than an explanation in any subsequent canonical envelope.
    #[pyfunction]
    pub(crate) fn result_error(rows: &Bound<'_, PyAny>) -> PyResult<String> {
        const REJECTED: &str = "任务结果未通过核验";
        let mut failure = None;
        for item in rows.try_iter()? {
            let row = item?.cast_into::<PyDict>()?;
            let err = dict_field!(&row, "error");
            if err.is_truthy()? {
                return err.str()?.extract();
            }
            for name in ["verification", "artifact_postcondition"] {
                let Some(report) = row.get_item(name)? else {
                    continue;
                };
                if report.is(PyBool::new(row.py(), false)) {
                    return Ok(REJECTED.into());
                }
                let Ok(report) = report.cast::<PyDict>() else {
                    continue;
                };
                let (mut reject, mut exempt) = (false, false);
                visit(report, true, None, |s| {
                    reject |= matches!(s, "unverified" | "not_verified" | "inconclusive")
                        || unfinished().any(|v| v == s);
                    exempt |= s == "not_required";
                })?;
                if reject
                    || flag!(report, "error")
                    || flag!(report, "success", false)
                    || flag!(report, "ok", false)
                    || flag!(report, "passed", false)
                    || flag!(report, "accepted", false)
                    || (!exempt && flag!(report, "verified", false))
                {
                    return message(report, &["error", "reason", "message"], REJECTED);
                }
            }
            let mut pending = false;
            let complete = visit(&row, false, None, |s| {
                pending |= unfinished().any(|v| v == s)
            })?;
            if pending
                || flag!(row, "reconciliation_required")
                || flag!(row, "requires_reconciliation")
                || flag!(row, "outcome_unknown", true)
                || flag!(row, "pending_approval")
                || flag!(row, "requires_token")
                || flag!(row, "needs_user_input")
                || (!complete
                    && (flag!(row, "execution_accepted", true) || flag!(row, "accepted", true)))
            {
                return message(&row, &["message"], "任务尚未完成");
            }
            let outputs = dict_field!(&row, "outputs");
            if !outputs.is_none() {
                let valid = if let Ok(dict) = outputs.cast::<PyDict>() {
                    dict.iter().all(|(_, v)| v.is_instance_of::<PyDict>())
                } else {
                    outputs
                        .cast::<pyo3::types::PyList>()
                        .is_ok_and(|items| items.iter().all(|v| v.is_instance_of::<PyDict>()))
                };
                if !valid {
                    return Ok("任务结果无效".into());
                }
            }
            if failure.is_none() && (flag!(row, "success", false) || flag!(row, "ok", false)) {
                failure = Some(row);
            }
        }
        match failure {
            Some(row) => message(&row, &["message", "summary"], "任务执行失败"),
            None => Ok(String::new()),
        }
    }

    fn explicit_no_effect(row: &Bound<'_, PyDict>) -> PyResult<bool> {
        Ok(crate::verification::text(row, "outcome", "not_executed")?
            && flag!(row, "committed", false))
    }

    #[pyfunction]
    fn proven_not_executed(data: &Bound<'_, PyDict>, rows: &Bound<'_, PyAny>) -> PyResult<bool> {
        let Some(execution) = crate::verification::child(data, "execution")? else {
            return Ok(false);
        };
        if !flag!(data, "success", false) || !explicit_no_effect(&execution)? {
            return Ok(false);
        }
        consistent_rejection(rows, false)
    }

    /// A historical 401/403 remains a visible rejection, never retry authority.
    /// No nested acknowledgement, wait, commit or conflicting effect may coexist.
    #[pyfunction]
    pub(crate) fn legacy_rejection(rows: &Bound<'_, PyAny>) -> PyResult<bool> {
        consistent_rejection(rows, true)
    }

    fn consistent_rejection(rows: &Bound<'_, PyAny>, legacy: bool) -> PyResult<bool> {
        for item in rows.try_iter()? {
            let row = item?.cast_into::<PyDict>()?;
            let mut valid = true;
            visit(&row, false, None, |s| {
                valid &= matches!(s, "failed" | "rejected" | "not_started" | "not_executed")
                    || (!legacy && matches!(s, "cancelled" | "expired"));
            })?;
            if !valid
                || flag!(row, "success")
                || flag!(row, "ok")
                || flag!(row, "verified")
                || flag!(row, "execution_accepted")
                || flag!(row, "accepted")
                || flag!(row, "pending_approval")
                || flag!(row, "requires_token")
                || flag!(row, "needs_user_input")
                || flag!(row, "requires_user_decision")
            {
                return Ok(false);
            }
            let effect = dict_field!(&row, "effect");
            if !effect.is_none() && !effect.eq("none")? {
                return Ok(false);
            }
            if legacy {
                if row.contains("execution")?
                    || flag!(row, "committed")
                    || flag!(row, "in_flight")
                    || flag!(row, "unknown")
                {
                    return Ok(false);
                }
                continue;
            }
            if flag!(row, "reconciliation_required")
                || flag!(row, "requires_reconciliation")
                || flag!(row, "outcome_unknown", true)
                || (row.contains("committed")? && !flag!(row, "committed", false))
            {
                return Ok(false);
            }
            if let Some(nested) = row.get_item("execution")? {
                let Ok(nested) = nested.cast::<PyDict>() else {
                    return Ok(false);
                };
                if !explicit_no_effect(nested)? {
                    return Ok(false);
                }
            }
            for key in ["in_flight", "unknown"] {
                if let Some(v) = row.get_item(key)? {
                    if !v.eq(0)? {
                        return Ok(false);
                    }
                }
            }
        }
        Ok(true)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("UNFINISHED_STATES", PyFrozenSet::new(m.py(), unfinished())?)?;
        m.add_function(wrap_pyfunction!(result_error, m)?)?;
        m.add_function(wrap_pyfunction!(proven_not_executed, m)?)?;
        m.add_function(wrap_pyfunction!(legacy_rejection, m)?)?;
        m.add_function(wrap_pyfunction!(execution_phase, m)?)?;
        m.add_function(wrap_pyfunction!(step_approval, m)?)?;
        m.add_function(wrap_pyfunction!(trace_status, m)?)?;
        m.add_function(wrap_pyfunction!(execution_wait_flags, m)?)?;
        m.add_function(wrap_pyfunction!(crate::dispatch::execution_rollup, m)?)?;
        m.add_function(wrap_pyfunction!(crate::dispatch::progress_units, m)?)?;
        m.add_function(wrap_pyfunction!(crate::dispatch::progress_summary, m)?)?;
        m.add_function(wrap_pyfunction!(crate::queue::queue_transition, m)?)?;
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
