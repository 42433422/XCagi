//! Workers yield receipts. Only an unambiguous completion may close the queue.
use crate::{
    queue::VERIFY,
    task::{task_state, WAITING},
};

/// None is an unresolved effect. An empty pending state is a settled receipt.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn dispatched_state<'a>(
    status: &'a str,
    exact: bool,
    clarify: bool,
    pending: Option<&'a str>,
) -> (&'a str, &'a str) {
    const INCOMPLETE: (&str, &str) = ("unknown", "worker_incomplete_state");
    match pending {
        None => VERIFY,
        Some("") if exact && status == "waiting_user" && clarify => ("waiting_input", ""),
        Some("") => match task_state("agent", status) {
            None | Some("created" | "queued" | "running") => INCOMPLETE,
            Some("unknown") => VERIFY,
            Some(state) => (state, ""),
        },
        Some(s) if !WAITING.contains(&s) => INCOMPLETE,
        Some(_) if exact && matches!(status, "cancelled" | "rejected") => (status, ""),
        Some(s) => (s, ""),
    }
}

/// No replacement code means preserve the host's original error verbatim.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn xiaox_outcome(
    state: &str,
    unknown: bool,
    complete: bool,
    token: bool,
    input: bool,
    error: bool,
) -> (&str, Option<&'static str>) {
    match state {
        _ if unknown => (VERIFY.0, Some(VERIFY.1)),
        "cancelled" | "rejected" => (state, Some("")),
        "completed" if complete => ("succeeded", Some("")),
        "waiting_user" if token => ("waiting_auth", Some("")),
        "waiting_user" if input => ("waiting_input", Some("")),
        // Running without a lease is the existing child-continuation marker.
        "waiting_user" | "running" => ("waiting_approval", Some("")),
        "failed" if !error => ("failed", Some("xiaox_request_failed")),
        s if s == "failed" || WAITING.contains(&s) => (s, None),
        _ => (VERIFY.0, Some(VERIFY.1)),
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn cross_module_outcome(
    status: &str,
    executed: bool,
    checkpoint: bool,
    success: Option<bool>,
) -> (&'static str, &'static str) {
    match success {
        _ if !executed => VERIFY,
        Some(true) if status == "completed" => ("succeeded", ""),
        Some(false) if status == "rejected" || !checkpoint => ("failed", "approval_rejected"),
        Some(false) if status == "failed" => ("failed", "cross_module_failed"),
        _ => VERIFY,
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn execution_rollup(states: Vec<String>, coordinating: bool) -> Option<&'static str> {
    let has = |label| states.iter().any(|s| s == label);
    let done = has("completed");
    let active = ["running", "waiting", "paused", "queued"];
    let stopped = ["failed", "cancelled"];
    match active.into_iter().chain(stopped).find(|&s| has(s)) {
        _ if has("unknown") => Some("unknown"),
        _ if coordinating => Some("running"),
        _ if states.is_empty() => None,
        _ if has("partial") || done && stopped.into_iter().any(has) => Some("partial"),
        Some(s) => Some(s),
        _ if !done => Some("not_started"),
        _ if has("not_started") => Some("partial"),
        _ => Some("completed"),
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn progress_units(states: Vec<String>) -> (usize, usize, usize) {
    let (completed, settled, current, _) = progress_summary(states, false, false);
    (completed, settled, current)
}

/// The first live file takes precedence over an earlier waiting file. A failed
/// file is settled but contributes no completion credit. Preserve Python's
/// distinct rounding order for file receipts and ordinary step progress.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn progress_summary(
    states: Vec<String>,
    files: bool,
    finished: bool,
) -> (usize, usize, usize, usize) {
    let n = states.len();
    let (mut completed, mut settled, mut current, mut live) = (0, 0, n, None);
    for (i, state) in states.iter().map(String::as_str).enumerate() {
        let done = state == "completed";
        completed += usize::from(done);
        let closed =
            done || state == "failed" || state == if files { "partial" } else { "skipped" };
        settled += usize::from(closed);
        if !closed || files && !done {
            current = current.min(i + 1);
        }
        if files && matches!(state, "previewing" | "executing" | "persisting") {
            live.get_or_insert(i + 1);
        }
    }
    let percent = if n == 0 {
        if finished {
            100.
        } else {
            0.
        }
    } else if files {
        (completed * 100) as f64 / n as f64
    } else {
        settled as f64 / n as f64 * 100.
    };
    (
        completed,
        settled,
        live.unwrap_or(current),
        (percent.round_ties_even() as usize).min(if finished { 100 } else { 99 }),
    )
}

#[cfg(feature = "python")]
use {
    crate::{envelopes::queue_pending, verification::Row},
    pyo3::{
        prelude::*,
        types::{PyDict, PyInt, PyList, PySet, PyType},
    },
};

/// Like Codex validate_loaded_v2_child, validate each loaded link before use.
/// XCAGI requires the original user, tenant and Mod even across employee hops.
#[cfg(feature = "python")]
#[pyfunction]
fn owns_ancestor_lease<'py>(
    mut run: Bound<'py, PyAny>,
    lease_run_id: &Bound<'py, PyAny>,
    scope: &Bound<'py, PyAny>,
    parent: &Bound<'py, PyAny>,
) -> PyResult<bool> {
    let owner = scope.call1((&run,))?;
    for _ in 0..64 {
        run = parent.call1((&run,))?;
        if run.is_none() || scope.call1((&run,))?.ne(&owner)? {
            break;
        }
        if run
            .getattr(pyo3::intern!(run.py(), "run_id"))?
            .eq(lease_run_id)?
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Codex state/src/runtime/reclamation.rs::visit measures the next pass
/// from completion. An overdue observer still owns its thread and SQL token.
#[cfg_attr(feature = "python", pyfunction)]
pub fn observer_due(
    stopped: bool,
    live: bool,
    elapsed: f64,
    progressed: bool,
    handoff: Option<f64>,
) -> bool {
    !stopped && !live && elapsed >= handoff.unwrap_or(if progressed { 1.0 } else { 30.0 })
}

#[cfg_attr(
    feature = "python",
    pyclass(module = "xcagi_core", subclass, get_all, set_all)
)]
pub struct RecoveryScan {
    pub started_at: f64,
    pub finished_at: f64,
    pub outcome: String,
    pub error_type: String,
}

impl Default for RecoveryScan {
    fn default() -> Self {
        Self {
            started_at: 0.0,
            finished_at: f64::NEG_INFINITY,
            outcome: "pending".into(),
            error_type: String::new(),
        }
    }
}

#[cfg_attr(feature = "python", pymethods)]
impl RecoveryScan {
    #[cfg(feature = "python")]
    #[new]
    #[pyo3(signature=(finished_at=None))]
    fn new(finished_at: Option<f64>) -> Self {
        Self {
            finished_at: finished_at.unwrap_or(f64::NEG_INFINITY),
            ..Self::default()
        }
    }

    pub fn begin(&mut self, now: f64, stopped: bool, live: bool, handoff: Option<f64>) -> bool {
        if !observer_due(stopped, live, now - self.finished_at, false, handoff) {
            return false;
        }
        self.started_at = now;
        self.outcome = "running".into();
        self.error_type.clear();
        true
    }

    pub fn finish(
        &mut self,
        now: f64,
        deadline: f64,
        stopped: bool,
        completed: bool,
        error: Option<String>,
    ) {
        self.finished_at = now;
        self.outcome = match () {
            _ if error.is_some() => "error",
            _ if !stopped && now >= deadline => "timeout",
            _ if completed => "ok",
            _ => "stopped",
        }
        .into();
        self.error_type = error.unwrap_or_default();
    }

    pub fn health(&self, now: f64, live: bool, timeout: f64) -> (bool, f64) {
        let end = if self.outcome == "running" {
            now
        } else {
            self.finished_at
        };
        (
            live && now - self.started_at >= timeout,
            (end - self.started_at).max(0.0),
        )
    }

    #[cfg(feature = "python")]
    fn snapshot<'py>(
        &self,
        py: Python<'py>,
        now: f64,
        live: bool,
        timeout: f64,
    ) -> PyResult<Row<'py>> {
        let (overdue, elapsed) = self.health(now, live, timeout);
        let row = PyDict::new(py);
        row.set_item(pyo3::intern!(py, "running"), live)?;
        row.set_item(pyo3::intern!(py, "outcome"), &self.outcome)?;
        row.set_item(pyo3::intern!(py, "deadline_exceeded"), overdue)?;
        row.set_item(pyo3::intern!(py, "error_type"), &self.error_type)?;
        row.set_item(pyo3::intern!(py, "elapsed_seconds"), elapsed)?;
        Ok(row)
    }
}

#[test]
fn scan_waits_for_release_and_preserves_errors() {
    let mut scan = RecoveryScan::default();
    assert!(scan.begin(10.0, false, false, None));
    assert_eq!(scan.health(41.0, true, 30.0), (true, 31.0));
    assert!(!scan.begin(42.0, false, true, None));
    scan.finish(42.0, 40.0, false, true, None);
    assert_eq!(scan.outcome, "timeout");
    assert!(!scan.begin(71.9, false, false, None));
    assert!(scan.begin(72.0, false, false, None));
    scan.finish(104.0, 102.0, true, false, Some("RuntimeError".into()));
    assert_eq!(scan.outcome, "error");
    assert!(!scan.begin(105.0, true, false, Some(0.05)));
}

/// Like Codex stage-one jobs, occupied slots remain charged until released.
/// The dispatcher holds its lock across admission and thread registration.
#[cfg(feature = "python")]
#[pyfunction]
fn queue_xiaox<'a, 'py>(
    state: &'a str,
    result: &Row<'py>,
    steps: &Bound<'py, PyType>,
) -> PyResult<(&'a str, Option<&'static str>)> {
    use crate::{context::View, outcomes::Receipt};
    let row = result.as_any();
    let complete = state == "completed" && row.yes("ok")?;
    let pending = queue_pending(result, steps, complete)?;
    let error = row.marked("error_code")?;
    let denied = !error
        && state == "failed"
        && row.field("failure_stage")?.equals("model")?
        && row
            .field("failure_kind")?
            .equals("model_admission_denied")?;
    let (status, code) = xiaox_outcome(
        state,
        pending.is_none(),
        complete && pending == Some(""),
        row.yes("requires_token")?,
        row.yes("needs_user_input")?,
        error || denied,
    );
    Ok((status, code.or(denied.then_some("model_admission_denied"))))
}

#[cfg(feature = "python")]
#[pyfunction]
fn recovery_read_available(
    reads: &Row<'_>,
    kind: &Bound<'_, PyAny>,
    run_id: &Bound<'_, PyAny>,
    workers: &Bound<'_, PyInt>,
) -> PyResult<bool> {
    if reads.contains((kind, run_id))? {
        return Ok(false);
    }
    // Configured worker counts are positive Python ints, possibly larger than usize.
    let mut slots = workers.extract::<usize>().unwrap_or(4).clamp(2, 4);
    for (key, _) in reads {
        if key.get_item(0)?.eq(kind)? {
            slots -= 1;
            if slots == 0 {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

/// Per-scope learning data must never enter the dispatcher snapshot.
#[cfg(feature = "python")]
#[pyfunction]
fn learning_snapshot<'py>(learning: &Row<'py>) -> PyResult<Row<'py>> {
    let py = learning.py();
    let result = PyDict::new(py);
    macro_rules! fields {
        ($($name:literal),*) => {[$(pyo3::intern!(py, $name)),*]};
    }
    for key in fields![
        "status",
        "reason",
        "updated",
        "backlog",
        "window_size",
        "error",
        "verified_samples",
        "blocked_missing_routing_decision",
        "blocked_independent_result_unavailable",
        "unverified_observations"
    ] {
        if let Some(value) = learning.get_item(key)? {
            result.set_item(key, value)?;
        }
    }
    let Some(scopes) = learning.get_item(pyo3::intern!(py, "scopes"))? else {
        return Ok(result);
    };
    let issues = PySet::empty(py)?;
    for item in scopes.try_iter()? {
        let Ok(scope) = item?.cast_into::<PyDict>() else {
            continue;
        };
        let reason = dict_field!(&scope, "reason");
        if !dict_field!(&scope, "error").is_truthy()? {
            reason.hash()?;
            if !matches!(
                reason.extract::<&str>(),
                Ok("torch_unavailable"
                    | "baseline_policy_unavailable"
                    | "missing_policy_scope"
                    | "candidate_update_failed"
                    | "consumer_error"
                    | "empty_window"
                    | "policy_release_authorization_unavailable")
            ) {
                continue;
            }
        }
        if reason.is_truthy()? {
            issues.add(reason.str()?)?;
        } else {
            issues.add("consumer_error")?;
        }
    }
    if !issues.is_empty() {
        let ordered = PyList::new(py, issues.iter())?;
        ordered.sort()?;
        result.set_item("scope_issues", ordered)?;
    }
    Ok(result)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RecoveryScan>()?;
    native_functions!(m;
        queue_pending, queue_xiaox, observer_due, dispatched_state, xiaox_outcome,
        cross_module_outcome, learning_snapshot, recovery_read_available, owns_ancestor_lease,
    )
}
