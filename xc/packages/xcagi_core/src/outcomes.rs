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
    pub(crate) unchecked_effect: bool,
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

use crate::context::View;
use serde_json::Value;

/// View the authenticated host object or its original JSON without coercing
/// numeric and string flags into boolean approval evidence.
pub trait Receipt: View {
    fn yes(&self, key: &'static str) -> Result<bool, Self::Error> {
        Ok(self.get(key)?.is_some_and(|v| v.is_true()))
    }
    fn no(&self, key: &'static str) -> Result<bool, Self::Error> {
        Ok(self.get(key)?.is_some_and(|v| v.is_false()))
    }
    fn marked(&self, key: &'static str) -> Result<bool, Self::Error> {
        self.get(key)?.map_or(Ok(false), |v| v.truthy())
    }
    fn is_false(&self) -> bool;
    fn hash_check(&self) -> Result<(), Self::Error>;
    fn run_id(&self) -> Result<bool, Self::Error>;
    fn states(&self, outcome: &mut Outcome) -> Result<bool, Self::Error>;
}

macro_rules! labels {
    ($($key:literal),*)=>{
        const LABELS:[&str;10]=[$($key),*];
        #[cfg(feature="python")]
        fn state_keys<'py>(py:pyo3::Python<'py>)->[&'py pyo3::Bound<'py,pyo3::types::PyString>;10]{
            [$(pyo3::intern!(py,$key)),*]
        }
    };
}
labels!(
    "state",
    "status",
    "outcome",
    "execution_state",
    "execution_status",
    "agent_status",
    "run_status",
    "execution_outcome",
    "exit_status",
    "verdict"
);

impl Receipt for &Value {
    fn is_false(&self) -> bool {
        self.as_bool() == Some(false)
    }
    fn hash_check(&self) -> Result<(), Self::Error> {
        Ok(())
    }
    fn run_id(&self) -> Result<bool, Self::Error> {
        Ok(self.as_str().is_some_and(|s| s.starts_with("run_")))
    }
    fn states(&self, outcome: &mut Outcome) -> Result<bool, Self::Error> {
        let mut completed = false;
        for &key in &LABELS[..9] {
            if let Some(label) = Value::get(self, key).and_then(Value::as_str) {
                let label = label
                    .trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
                    .to_lowercase();
                let state = canonical_state(&label);
                completed |= state == "completed";
                outcome.observe_state(state);
            }
        }
        Ok(completed)
    }
}

impl Outcome {
    fn flags<R: Receipt>(&mut self, row: &R) -> Result<(), R::Error> {
        self.waits[0] |= row.marked("requires_token")?;
        self.waits[1] |= row.marked("pending_approval")?;
        self.waits[2] |= row.marked("needs_user_input")?;
        Ok(())
    }
    pub(crate) fn scan<R: Receipt>(
        rows: impl IntoIterator<Item = Result<R, R::Error>>,
        check_pending: bool,
        stop_on_unknown: bool,
    ) -> Result<Self, R::Error> {
        let (facts, pending_error) = Self::scan_deferred(rows, check_pending, stop_on_unknown)?;
        if let Some(error) = pending_error {
            if !facts.unknown && !facts.waits.contains(&true) {
                return Err(error);
            }
        }
        Ok(facts)
    }

    pub(crate) fn scan_deferred<R: Receipt>(
        rows: impl IntoIterator<Item = Result<R, R::Error>>,
        check_pending: bool,
        stop_on_unknown: bool,
    ) -> Result<(Self, Option<R::Error>), R::Error> {
        let mut facts = Self::default();
        let mut pending_error = None;
        for item in rows {
            let row = item?;
            let completed = row.states(&mut facts)?;
            facts.unknown |= row.marked("reconciliation_required")?
                || row.marked("requires_reconciliation")?
                || row.yes("outcome_unknown")?;
            if stop_on_unknown && facts.unknown {
                break;
            }
            facts.flags(&row)?;
            facts.accepted |=
                !completed && (row.yes("execution_accepted")? || row.yes("accepted")?);
            if facts.effect.is_some() || pending_error.is_some() {
                continue;
            }
            if let Some(report) = row.get("verification")?.filter(View::is_object) {
                if report.field("protocol")?.string() == Some(crate::verification::PROTOCOL)
                    && report.no("accepted")?
                {
                    if let Some(state) = row.get("execution_state")? {
                        if let Some(label) = state.string() {
                            facts.acknowledge(label)
                        } else if check_pending {
                            pending_error = state.hash_check().err();
                        } else {
                            facts.unchecked_effect = true;
                        }
                    }
                }
            }
        }
        Ok((facts, pending_error))
    }
}

pub fn execution_facts(
    output: &Value,
    include_execution: bool,
) -> (&'static str, &'static str, bool, bool) {
    let rows = crate::envelopes::records(output, include_execution);
    Outcome::scan(rows.iter().map(|r| Ok(r.as_ref())), false, false)
        .unwrap()
        .project()
}

#[cfg(feature = "python")]
pub(crate) use python::{
    assessment, execution_outcome, execution_phase, execution_wait_flags, legacy_rejection,
    message, register, result_error, scan_error, step_approval, visit,
};

/// Approval takes precedence over a simultaneous request for user input.
pub fn workflow_wait<R: Receipt>(
    rows: impl IntoIterator<Item = Result<R, R::Error>>,
) -> Result<Option<&'static str>, R::Error> {
    let mut wait = None;
    for item in rows {
        let row = item?;
        if row.marked("requires_approval")? {
            return Ok(Some("waiting_approval"));
        }
        if row.marked("requires_confirmation")? || row.marked("requires_user_decision")? {
            wait = Some("waiting_user");
        }
    }
    Ok(wait)
}

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBool, PyDict, PyFrozenSet, PySet},
    };

    impl Receipt for Bound<'_, PyAny> {
        fn is_false(&self) -> bool {
            self.is(PyBool::new(self.py(), false))
        }
        fn hash_check(&self) -> PyResult<()> {
            self.hash().map(drop)
        }
        fn run_id(&self) -> PyResult<bool> {
            Ok(self.str()?.to_string_lossy().starts_with("run_"))
        }
        fn states(&self, outcome: &mut Outcome) -> PyResult<bool> {
            visit(self.cast()?, false, None, |s| outcome.observe_state(s))
        }
    }

    // Preserve Python str(value).strip().lower() on protocol envelopes only.
    pub(crate) fn visit(
        row: &Bound<'_, PyDict>,
        verdict: bool,
        states: Option<&Bound<'_, PySet>>,
        mut observe: impl FnMut(&str),
    ) -> PyResult<bool> {
        let py = row.py();
        let mut completed = false;
        let keys = state_keys(py);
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
            facts.flags(row.as_any())?;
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
        Ok(Outcome::scan(rows.try_iter()?, check_pending, stop_on_unknown)?.project())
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

    fn report_error(row: &Bound<'_, PyDict>) -> PyResult<Option<String>> {
        const REJECTED: &str = "任务结果未通过核验";
        for name in ["verification", "artifact_postcondition"] {
            let Some(report) = row.get_item(name)? else {
                continue;
            };
            if report.is(PyBool::new(row.py(), false)) {
                return Ok(Some(REJECTED.into()));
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
                return message(report, &["error", "reason", "message"], REJECTED).map(Some);
            }
        }
        Ok(None)
    }

    #[pyfunction]
    fn workflow_interaction(rows: &Bound<'_, PyAny>) -> PyResult<Option<&'static str>> {
        workflow_wait(rows.try_iter()?)
    }

    #[pyfunction]
    fn workflow_rejection(rows: &Bound<'_, PyAny>, codes: &Bound<'_, PyAny>) -> PyResult<bool> {
        for item in rows.try_iter()? {
            let row = item?.cast_into::<PyDict>()?;
            let mut local = true;
            visit(&row, false, None, |s| {
                local &= matches!(s, "failed" | "not_started" | "not_executed")
            })?;
            if !local
                || report_error(&row)?.is_some_and(|s| !s.is_empty())
                || workflow_wait([Ok(row.clone().into_any())])?.is_some()
            {
                return Ok(false);
            }
            if let Some(code) = row
                .get_item(intern!(row.py(), "error_code"))?
                .filter(|v| !v.is_none())
            {
                if !code.is_instance_of::<pyo3::types::PyString>()
                    || (code.is_truthy()? && !codes.contains(code)?)
                {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }

    // Preserve first explicit negative check. A bare failure flag is weaker
    // than an explanation in any subsequent canonical envelope.
    #[derive(Default)]
    struct Errors<'py> {
        failure: Option<Bound<'py, PyDict>>,
        explicit: Option<String>,
    }
    impl<'py> Errors<'py> {
        fn observe(&mut self, row: &Bound<'py, PyAny>) -> PyResult<()> {
            if self.explicit.is_none() {
                let row = row.cast::<PyDict>()?;
                self.explicit = Self::error(row)?;
                if self.explicit.is_none()
                    && self.failure.is_none()
                    && (flag!(row, "success", false) || flag!(row, "ok", false))
                {
                    self.failure = Some(row.clone());
                }
            }
            Ok(())
        }
        fn error(row: &Bound<'py, PyDict>) -> PyResult<Option<String>> {
            let err = dict_field!(row, "error");
            if err.is_truthy()? {
                return err.str()?.extract().map(Some);
            }
            if let Some(error) = report_error(row)? {
                return Ok(Some(error));
            }
            let mut pending = false;
            let complete = visit(row, false, None, |s| {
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
                return message(row, &["message"], "任务尚未完成").map(Some);
            }
            let outputs = dict_field!(row, "outputs");
            if !outputs.is_none() {
                let valid = if let Ok(dict) = outputs.cast::<PyDict>() {
                    dict.iter().all(|(_, v)| v.is_instance_of::<PyDict>())
                } else {
                    outputs
                        .cast::<pyo3::types::PyList>()
                        .is_ok_and(|items| items.iter().all(|v| v.is_instance_of::<PyDict>()))
                };
                if !valid {
                    return Ok(Some("任务结果无效".into()));
                }
            }
            Ok(None)
        }
        fn finish(self) -> PyResult<String> {
            match (self.explicit, self.failure) {
                (Some(error), _) => Ok(error),
                (_, Some(row)) => message(&row, &["message", "summary"], "任务执行失败"),
                _ => Ok(String::new()),
            }
        }
    }
    #[pyfunction]
    pub(crate) fn result_error(rows: &Bound<'_, PyAny>) -> PyResult<String> {
        scan_error(rows.try_iter()?)
    }

    pub(crate) fn scan_error<'py>(
        rows: impl Iterator<Item = PyResult<Bound<'py, PyAny>>>,
    ) -> PyResult<String> {
        let mut errors = Errors::default();
        for item in rows {
            errors.observe(&item?)?;
            if errors.explicit.is_some() {
                break;
            }
        }
        errors.finish()
    }

    // One envelope walk. An early failure does not settle a later unknown write.
    // Only the boolean task view can stop immediately on unknown evidence.
    pub(crate) fn assessment<'py>(
        data: &Bound<'py, PyDict>,
        steps: &Bound<'py, pyo3::types::PyType>,
        task: bool,
    ) -> PyResult<(String, bool)> {
        let mut errors = Errors::default();
        let rows = crate::envelopes::python_rows(data, steps, false).map(|item| {
            let row = item?;
            errors.observe(&row)?;
            Ok(row)
        });
        let facts = Outcome::scan(rows, false, task)?;
        if task && facts.unknown {
            return Ok((String::new(), true));
        }
        Ok((errors.finish()?, facts.project().3))
    }

    #[pyfunction]
    fn result_assessment<'py>(
        data: &Bound<'py, PyDict>,
        steps: &Bound<'py, pyo3::types::PyType>,
    ) -> PyResult<(String, bool)> {
        assessment(data, steps, false)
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
        native_functions!(m;
            workflow_interaction, workflow_rejection, result_assessment, result_error,
            proven_not_executed, legacy_rejection, execution_phase, step_approval, trace_status,
            execution_wait_flags, crate::dispatch::execution_rollup,
            crate::dispatch::progress_units, crate::dispatch::progress_summary,
            crate::queue::queue_transition, execution_result_states, execution_outcome,
        )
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

#[test]
fn approval_outranks_user_input_in_workflow_output() {
    let data =
        serde_json::json!({"requires_user_decision":true,"execution":{"requires_approval":true}});
    let rows = crate::envelopes::records(&data, true);
    assert_eq!(
        workflow_wait(rows.iter().map(|v| Ok(v.as_ref()))).unwrap(),
        Some("waiting_approval")
    );
}
