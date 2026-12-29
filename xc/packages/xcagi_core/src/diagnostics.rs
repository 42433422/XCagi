//! Like Codex app-server/src/thread_status.rs::loaded_thread_status, active
//! requests take precedence over inactivity. This observer never owns a lease.
use crate::task::{task_state, TERMINAL};

type Label = &'static str;
type Time = Option<f64>;
pub type Finding = (Label, String, String);
pub const ACTIVE: &[&str] = &[
    "queued",
    "claimed",
    "planning",
    "running",
    "retrying",
    "submitted",
    "accepted",
];
pub const WAITING: &[&str] = &[
    "waiting_user",
    "waiting_input",
    "waiting_approval",
    "waiting_auth",
    "paused",
];
const LAYERS: &[(&str, &str)] = &[
    ("model", "model"),
    ("planning", "planning"),
    ("planner", "planning"),
    ("tool", "tool"),
    ("business", "tool"),
    ("persistence", "persistence"),
    ("database", "persistence"),
    ("storage", "persistence"),
    ("goal_verification", "verification"),
    ("verification", "verification"),
    ("quality_control", "verification"),
    ("collaboration", "collaboration"),
    ("handoff", "collaboration"),
    ("delivery", "delivery"),
    ("runtime", "runtime"),
];

fn finding(layer: Label, kind: &str, code: &str) -> Option<Finding> {
    Some((layer, kind.into(), code.into()))
}

#[derive(Default)]
pub struct Snapshot<'a> {
    pub status: &'a str,
    pub queue: &'a str,
    pub now: f64,
    pub threshold: f64,
    pub updated: Time,
    pub queue_updated: Time,
    pub lease: Time,
    pub available: Time,
}

#[derive(Default)]
pub struct Facts {
    pub failure: (String, String, String),
    pub waiting_input: bool,
    pub coordinator: bool,
    pub child: bool,
    pub verification: bool,
    pub deadline: Time,
    pub verification_lease: Time,
}

impl Snapshot<'_> {
    fn suppressed(&self) -> bool {
        matches!(
            self.status,
            "completed" | "succeeded" | "cancelled" | "rejected"
        ) || WAITING.contains(&self.status)
            || WAITING.contains(&self.queue)
    }
    fn terminal_pair(&self) -> bool {
        let terminal = |state| state == "completed" || TERMINAL.contains(&state);
        terminal(self.status) && terminal(self.queue)
    }
    fn conflict(&self) -> bool {
        self.terminal_pair()
            && self
                .updated
                .zip(self.queue_updated)
                .is_some_and(|(a, b)| self.overdue(a.max(b)))
            && self.lease.is_none_or(|t| t <= self.now)
            && task_state("execution", self.status) != task_state("execution", self.queue)
    }
    fn overdue(&self, t: f64) -> bool {
        self.now - t > self.threshold.max(30.0)
    }
    pub fn observe<E>(
        &self,
        missing: bool,
        read: impl FnOnce() -> Result<Facts, E>,
    ) -> Result<Option<Finding>, E> {
        if self.conflict() {
            return Ok(finding(
                "runtime",
                "state_conflict",
                "run_queue_state_conflict",
            ));
        }
        if self.suppressed() {
            return Ok(None);
        }
        Ok(self.classify(missing, read()?))
    }
    fn classify(&self, missing: bool, facts: Facts) -> Option<Finding> {
        let expired = |t: f64| t + 5.0 < self.now;
        let stale = self.updated.is_some_and(|t| self.overdue(t));
        let (stage, code, fallback) = facts.failure;
        let child = !facts.waiting_input && !facts.coordinator && facts.child;
        if child && missing && stale {
            return finding(
                "collaboration",
                "child_receipt_missing",
                "child_receipt_missing",
            );
        }
        if !facts.waiting_input
            && !child
            && facts.verification
            && facts.verification_lease.is_some_and(expired)
        {
            return finding(
                "verification",
                "deadline_exceeded",
                "verification_lease_expired",
            );
        }
        if (facts.waiting_input || child || facts.verification)
            && (!matches!(self.status, "failed" | "blocked" | "unknown")
                || stage.is_empty()
                || matches!(
                    code.as_str(),
                    "goal_evidence_pending" | "goal_verification_required"
                ))
        {
            return None;
        }
        match code.as_str() {
            "model_usage_unknown" => return finding("model", &code, &code),
            "business_outcome_unknown" => return finding("tool", &code, &code),
            _ => {}
        }
        if self.status == "unknown" || self.queue == "unknown" {
            return finding("unknown", "outcome_unknown", "outcome_unknown");
        }
        if !stage.is_empty() || matches!(self.status, "failed" | "timed_out") {
            let key = if stage.is_empty() { fallback } else { stage };
            let layer = LAYERS
                .iter()
                .find(|(k, _)| *k == key)
                .map_or("unknown", |p| p.1);
            let default = "unclassified_failure";
            return Some((
                layer,
                if layer == "unknown" {
                    default.into()
                } else {
                    format!("{layer}_failed")
                },
                if code.is_empty() {
                    default.into()
                } else {
                    code
                },
            ));
        }
        let deadline = facts.deadline.filter(|_| facts.coordinator);
        if deadline.is_some_and(expired) {
            return finding("runtime", "deadline_exceeded", "active_deadline_exceeded");
        }
        if matches!(self.queue, "running" | "claimed") && self.lease.is_some_and(expired) {
            return finding("runtime", "lease_expired", "worker_lease_expired");
        }
        if self.queue == "queued" || self.status == "queued" {
            if self.available.is_some_and(|t| self.overdue(t)) {
                return finding("runtime", "queue_overdue", "queue_overdue");
            }
        } else if ACTIVE.contains(&self.status) && stale && deadline.is_none() {
            return finding("runtime", "progress_stalled", "progress_stalled");
        }
        None
    }
}

// The publisher needs the reason, but the diagnostic classifier consumes
// only the stage and kind. Never copy free text into the public finding.
pub type Failure = (String, String, String);
pub fn runtime_fault<V: crate::outcomes::Receipt + crate::plan::Record>(
    meta: &V,
    result: &V,
    render: impl Fn(&V) -> Result<String, V::Error>,
    unsettled: impl Fn(&V) -> Result<bool, V::Error>,
) -> Result<Failure, V::Error> {
    let select = |fields: &[(&V, Label)], default: &str| -> Result<String, V::Error> {
        for (row, key) in fields {
            if let Some(v) = row.get(key)? {
                if v.truthy()? {
                    return render(&v);
                }
            }
        }
        Ok(default.into())
    };
    let exit = result.field("exit_status")?;
    exit.hash_check()?;
    if let Some(status @ ("goal_verification_required" | "goal_verification_invalid_gap")) =
        exit.string()
    {
        let report = meta.field("runtime_goal_verification")?;
        if report.truthy()? {
            report.dictionary()?;
        }
        let kind = if status == "goal_verification_invalid_gap" {
            status.into()
        } else {
            select(&[(&report, "error_code")], status)?
        };
        return Ok((
            "goal_verification".into(),
            kind,
            select(&[(&report, "feedback"), (result, "error")], "")?,
        ));
    }
    let state = result.field("execution_state")?;
    if state.equals("unknown")? || result.marked("model_reconciliation_required")? {
        let reason = select(&[(result, "error")], "")?;
        for key in ["xiaox_runtime", "codex_runtime"] {
            let runtime = meta.field(key)?;
            if runtime.truthy()? && unsettled(&runtime)? {
                return Ok(("model".into(), "model_usage_unknown".into(), reason));
            }
        }
        return Ok(("business".into(), "business_outcome_unknown".into(), reason));
    }
    if !result.marked("ok")? {
        state.hash_check()?;
        if matches!(state.string(), Some("blocked" | "failed")) {
            let kind = select(
                &[
                    (meta, "runtime_failure_kind"),
                    (result, "error_code"),
                    (result, "exit_status"),
                ],
                "runtime_failed",
            )?;
            let stage = match kind.as_str() {
                "model_call_budget_exhausted" => "model".into(),
                "tool_call_budget_exhausted" | "tool_loop_detected" => "planning".into(),
                _ => select(&[(meta, "runtime_failure_stage")], "runtime")?,
            };
            return Ok((
                stage,
                kind,
                select(&[(meta, "runtime_failure_reason"), (result, "error")], "")?,
            ));
        }
    }
    Ok(Default::default())
}

#[test]
fn wait_and_terminal_evidence_precede_timeouts() {
    use serde_json::json;
    let result = json!({"model_reconciliation_required":true,"error":"private"});
    let meta = json!({"codex_runtime":{"model_reconciliation_required":true}});
    let (stage, code, reason) = runtime_fault(
        &&meta,
        &&result,
        |v| Ok(v.as_str().unwrap().into()),
        |v| Ok(v["model_reconciliation_required"] == true),
    )
    .unwrap();
    assert_eq!(reason, "private");
    let mut snap = Snapshot {
        status: "running",
        queue: "running",
        now: 1000.,
        updated: Some(1.),
        lease: Some(2.),
        ..Default::default()
    };
    let input = || {
        Ok::<_, ()>(Facts {
            failure: (stage.clone(), code.clone(), String::new()),
            ..Default::default()
        })
    };
    assert_eq!(
        snap.observe(false, input).unwrap(),
        finding("model", "model_usage_unknown", "model_usage_unknown")
    );
    snap.status = "waiting_approval";
    assert_eq!(snap.observe::<()>(false, || panic!()), Ok(None));
    snap.status = "completed";
    snap.queue = "failed";
    snap.queue_updated = Some(2.);
    assert_eq!(
        snap.observe::<()>(false, || panic!()).unwrap(),
        finding("runtime", "state_conflict", "run_queue_state_conflict")
    );
}

#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::verification::{child, flag, text, Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBool, PyDict, PyFrozenSet, PyString},
    };
    type Object<'a> = Bound<'a, PyAny>;

    fn field<'a>(row: &Row<'a>, key: &str) -> PyResult<Option<Object<'a>>> {
        match row.get_item(key)? {
            Some(v) if v.is_truthy()? => Ok(Some(v)),
            _ => Ok(None),
        }
    }
    fn first(row: &Row<'_>, key: &str, default: &str) -> PyResult<String> {
        field(row, key)?.map_or_else(|| Ok(default.into()), |v| v.str()?.extract())
    }

    #[pyfunction]
    fn runtime_fault(meta: &Row<'_>, result: &Row<'_>) -> PyResult<Failure> {
        super::runtime_fault(
            meta.as_any(),
            result.as_any(),
            |v| v.str()?.extract(),
            |r| crate::request::model_unsettled(r.cast()?, false),
        )
    }

    fn stamp(value: Option<Object<'_>>, normalize: &Object<'_>) -> PyResult<Time> {
        let Some(v) = value else { return Ok(None) };
        if v.is_none() || v.is_instance_of::<PyBool>() {
            return Ok(None);
        }
        if !v.is_instance_of::<PyString>() {
            if let Ok(n) = v.extract::<f64>() {
                return Ok((n > 0.0 && n.is_finite()).then_some(n));
            }
        }
        normalize.call1((v,))?.extract()
    }

    fn live(group: Option<Row<'_>>) -> PyResult<bool> {
        if let Some(rows) = group {
            for (_, v) in rows.iter() {
                if let Ok(r) = v.cast::<PyDict>() {
                    let state = if let Some(s) = field(r, "status")? {
                        s
                    } else {
                        dict_field!(r, "state")
                    };
                    let s = state.str()?;
                    let token = s.to_str()?;
                    if ACTIVE.contains(&token) || WAITING.contains(&token) {
                        return Ok(true);
                    }
                }
            }
        }
        Ok(false)
    }

    fn read(run: &Object<'_>, normalize: &Object<'_>) -> PyResult<Facts> {
        let py = run.py();
        let meta = run
            .getattr(intern!(py, "metadata"))?
            .cast_into::<PyDict>()?;
        let output = run
            .getattr(intern!(py, "final_output"))?
            .cast_into::<PyDict>()?;
        let nested = child(&output, "xiaox_result")?.filter(|o| !o.is_empty());
        let (stage, code, _) = runtime_fault(&meta, nested.as_ref().unwrap_or(&output))?;
        let mut facts = Facts {
            failure: (stage, code, first(&meta, "runtime_failure_stage", "")?),
            ..Default::default()
        };
        let runtime = child(&meta, "xiaox_runtime")?;
        if let Some(r) = &runtime {
            facts.waiting_input = dict_field!(r, "waiting_input").is_truthy()?;
            if facts.waiting_input {
                return Ok(facts);
            }
            facts.coordinator = flag(r, "coordinator_active", true)?;
            if facts.coordinator {
                facts.deadline = stamp(r.get_item("deadline_at")?, normalize)?;
            }
        }
        if !facts.coordinator
            && (live(child(&meta, "child_results")?)?
                || match runtime {
                    Some(r) => live(child(&r, "calls")?)?,
                    None => false,
                })
        {
            facts.child = true;
            return Ok(facts);
        }
        for item in run.getattr(intern!(py, "tool_calls"))?.try_iter()? {
            let item = item?;
            if item
                .getattr(intern!(py, "status"))?
                .eq(intern!(py, "completed"))?
            {
                let md = item.getattr(intern!(py, "metadata"))?;
                if let Some(check) = child(md.cast()?, "verification")? {
                    if text(&check, "status", "pending")? {
                        facts.verification = true;
                        if let Some(r) = child(&meta, "verification_recovery")? {
                            facts.verification_lease =
                                stamp(r.get_item("lease_until")?, normalize)?;
                        }
                        break;
                    }
                }
            }
        }
        Ok(facts)
    }

    #[pyfunction]
    fn diagnose_snapshot(
        run: &Object<'_>,
        execution: &Object<'_>,
        now: f64,
        threshold: f64,
        missing: bool,
        normalize: &Object<'_>,
    ) -> PyResult<Option<Finding>> {
        let py = run.py();
        let status = run.getattr(intern!(py, "status"))?;
        let queue = execution
            .getattr_opt(intern!(py, "state"))?
            .map(|s| s.str())
            .transpose()?;
        let queue = queue
            .as_ref()
            .map(|q| q.to_str())
            .transpose()?
            .unwrap_or("");
        let status = status.extract()?;
        let mut snap = Snapshot {
            status,
            queue,
            now,
            threshold,
            ..Default::default()
        };
        if !snap.terminal_pair() && snap.suppressed() {
            return Ok(None);
        }
        snap.updated = stamp(run.getattr_opt(intern!(py, "updated_at"))?, normalize)?;
        if snap.terminal_pair() {
            snap.queue_updated =
                stamp(execution.getattr_opt(intern!(py, "updated_at"))?, normalize)?;
        }
        if snap.terminal_pair() || matches!(queue, "running" | "claimed") {
            snap.lease = stamp(
                execution.getattr_opt(intern!(py, "lease_expires_at"))?,
                normalize,
            )?;
        }
        if status == "queued" || queue == "queued" {
            snap.available = stamp(
                execution.getattr_opt(intern!(py, "available_at"))?,
                normalize,
            )?;
        }
        snap.observe(missing, || read(run, normalize))
    }
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        let py = m.py();
        m.add_function(wrap_pyfunction!(diagnose_snapshot, m)?)?;
        m.add_function(wrap_pyfunction!(self::runtime_fault, m)?)?;
        m.add("DIAGNOSTIC_ACTIVE", PyFrozenSet::new(py, ACTIVE)?)?;
        m.add("DIAGNOSTIC_WAITING", PyFrozenSet::new(py, WAITING)?)?;
        m.add(
            "DIAGNOSTIC_STATES",
            PyFrozenSet::new(
                py,
                ACTIVE.iter().chain(WAITING).chain(&TERMINAL).chain(&[
                    "blocked",
                    "unknown",
                    "completed",
                    "pending",
                    "reserved",
                    "settled",
                ]),
            )?,
        )?;
        m.add(
            "DIAGNOSTIC_STAGES",
            PyFrozenSet::new(py, LAYERS.iter().map(|p| p.0))?,
        )?;
        m.add(
            "DIAGNOSTIC_LAYERS",
            PyFrozenSet::new(py, LAYERS.iter().map(|p| p.1).chain(["unknown"]))?,
        )?;
        m.add(
            "DIAGNOSTIC_CODES",
            PyFrozenSet::new(py, CODES.split_ascii_whitespace())?,
        )
    }

    const CODES: &str =
        "runtime_budget_exhausted model_call_budget_exhausted tool_call_budget_exhausted
tool_loop_detected runtime_policy_blocked permission_denied invalid_params
context_window_exceeded model_request_timeout model_request_failed model_response_invalid
llm_timeout rate_limited goal_verification_timeout goal_verification_unavailable
goal_evidence_pending goal_evidence_conflict verification_source_unavailable database_locked
sqlite_locked database_unavailable tool_timeout delivery_unavailable model_usage_unknown
business_outcome_unknown outcome_unknown worker_lease_expired active_deadline_exceeded
verification_lease_expired queue_overdue progress_stalled unclassified_failure
child_receipt_missing run_queue_state_conflict";
}

#[cfg(feature = "python")]
pub use host::register;
