//! Source-bound C0–C5 advice. As in Codex context_window, an unknown limit
//! is distinct from zero. A strategy never reserves a worker or grants a tool.
use crate::context::{Meter, View};
#[cfg(feature = "python")]
use crate::runtime_receipts::attr;
#[cfg(feature = "python")]
use crate::verification::{flag, Row};
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
};
use std::collections::{BTreeSet, HashMap};

#[cfg(feature = "python")]
type Value<'py> = Bound<'py, PyAny>;
type Text = &'static str;
pub const STRATEGIES: [Text; 6] = [
    "direct_answer",
    "single_tool",
    "single_agent",
    "plan_graph",
    "multi_agent",
    "persistent_goal",
];

#[derive(Default, serde::Deserialize)]
#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct Quote {
    pub source_id: String,
    pub source_excerpt: String,
}
#[derive(Default, serde::Deserialize)]
#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct Goal {
    pub requested: bool,
    pub evidence: Vec<String>,
}
#[derive(Default, serde::Deserialize)]
#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct Collaboration {
    pub needed: bool,
    pub benefit: f64,
    pub cost: f64,
}
#[derive(Default, serde::Deserialize)]
#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct Assessment {
    pub intent: String,
    pub explicit_goals: Vec<Quote>,
    pub implicit_prerequisites: Vec<Quote>,
    pub constraints: Vec<Quote>,
    pub required_tools: Vec<String>,
    pub persistent_goal: Goal,
    pub collaboration: Collaboration,
    pub confidence: f64,
}
#[derive(Default, serde::Deserialize)]
#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct Host {
    pub catalogue_complete: bool,
    pub available_tools: Vec<String>,
    pub plan_nodes: usize,
    pub plan_edges: usize,
    pub critical_path: usize,
    pub observed_tool_calls: usize,
    pub completed_tool_calls: usize,
    pub external_wait: bool,
    pub unknown_effects: bool,
    pub can_delegate: bool,
    pub can_plan_graph: bool,
    pub can_persist_goal: bool,
    pub remaining_tokens: Option<u32>,
    pub data_sources: usize,
    pub data_formats: Vec<String>,
    pub data_bytes: u64,
    pub data_coverage_complete: bool,
}

fn source_errors(a: &Assessment, sources: HashMap<String, String>) -> Vec<String> {
    let mut errors = Vec::new();
    let actions = a.explicit_goals.iter().chain(&a.implicit_prerequisites);
    if actions.clone().chain(&a.constraints).any(|q| {
        !sources
            .get(&q.source_id)
            .is_some_and(|s| s.contains(&q.source_excerpt))
    }) {
        errors.push("source_excerpt_not_in_original_goal".into());
    }
    if matches!(a.intent.as_str(), "execution" | "persistent_goal")
        && actions.clone().any(|q| q.source_id.starts_with("history:"))
    {
        errors.push("historical_context_cannot_authorize_new_actions".into());
    }
    if !a.explicit_goals.iter().any(|q| q.source_id == "request") {
        errors.push("original_request_not_represented".into());
    }
    let goal = &a.persistent_goal;
    if goal.requested
        && goal.evidence.iter().any(|q| {
            !sources
                .iter()
                .any(|(id, s)| !id.starts_with("history:") && s.contains(q))
        })
    {
        errors.push("persistent_goal_not_in_current_authority".into());
    }
    match (goal.requested, a.intent.as_str()) {
        (false, "persistent_goal") => errors.push("persistent_goal_evidence_missing".into()),
        (true, intent) if intent != "persistent_goal" => {
            errors.push("persistent_goal_intent_conflict".into())
        }
        _ => {}
    }
    errors
}

pub type Scores = HashMap<String, (Option<u8>, f64)>;
fn classify(
    a: &Assessment,
    h: &Host,
    d: &Scores,
    edges: usize,
    plan_only: bool,
    elevated: bool,
) -> usize {
    let score = |k: &str| d.get(k).and_then(|x| x.0).unwrap_or(0);
    let data = h.data_sources > 1
        || h.data_bytes > 10_000_000
        || h.data_formats.windows(2).any(|pair| pair[0] != pair[1]);
    let tools = a.required_tools.len();
    if tools == 0
        && h.observed_tool_calls == 0
        && !data
        && (plan_only || a.intent == "consultation")
    {
        0
    } else if a.intent == "persistent_goal" {
        5
    } else if score("domain") >= 3 && score("collaboration") >= 3 {
        4
    } else if h.plan_edges > 1
        || h.critical_path > 2
        || edges > 1
        || score("dependency") >= 3
        || score("planning") >= 4
    {
        3
    } else if h.observed_tool_calls > 1
        || h.plan_nodes > 1
        || tools > 1
        || a.explicit_goals.len() > 1
        || !a.implicit_prerequisites.is_empty()
        || edges > 0
        || h.external_wait
        || data
        || elevated
    {
        2
    } else {
        usize::from(a.intent == "execution" || tools > 0)
    }
}

pub type Advice = (f64, Option<usize>, (Text, Text, Text), Vec<String>);
#[cfg_attr(feature = "python", pyfunction)]
pub fn complexity_advice(
    a: Assessment,
    h: Host,
    d: Scores,
    sources: HashMap<String, String>,
    bounds: (bool, usize, bool, Option<usize>),
    budget: Vec<String>,
) -> Advice {
    let (plan_only, edges, conflicts, old) = bounds;
    let mut reasons = source_errors(&a, sources);
    let mut confidence = a.confidence;
    let mut incomplete = !h.data_coverage_complete;
    let mut elevated = false;
    for &(score, certainty) in d.values() {
        confidence = confidence.min(certainty);
        incomplete |= score.is_none();
        elevated |= score >= Some(2);
    }
    if reasons.is_empty() && (confidence < MIN_CONFIDENCE || incomplete) {
        reasons.push("complexity_evidence_incomplete_or_low_confidence".into());
    }
    if !reasons.is_empty() {
        let status = if budget.is_empty() {
            "unknown"
        } else {
            "blocked"
        };
        reasons.extend(budget);
        let pause = ("safe_pause", "safe_pause", status);
        return (confidence, None, pause, reasons);
    }
    let mut level = classify(&a, &h, &d, edges, plan_only, elevated);
    reasons.push("source_bound_sdk_assessment".into());
    match old {
        Some(prior) if level < prior && (h.unknown_effects || h.completed_tool_calls > 0) => {
            level = prior;
            reasons.push("progress_or_unknown_effects_prevent_downgrade".into());
        }
        Some(prior) if level < prior => {
            reasons.push("reassessment_reduces_unneeded_orchestration".into())
        }
        Some(prior) if level > prior => reasons.push("new_evidence_raises_complexity".into()),
        _ => {}
    }
    let preferred = if plan_only {
        reasons.push("plan_deliverable_does_not_authorize_execution".into());
        STRATEGIES[if a.required_tools.is_empty() { 0 } else { 2 }]
    } else {
        STRATEGIES.get(level).copied().unwrap_or("safe_pause")
    };
    let mut missing: BTreeSet<_> = a.required_tools.into_iter().collect();
    for name in h.available_tools {
        missing.remove(&name);
    }
    let c = a.collaboration;
    let delegate = h.can_delegate && c.needed && c.benefit > c.cost;
    let block = |reason| ("safe_pause", "blocked", reason);
    let degrade = |reason| ("single_agent", "degraded", reason);
    let (mut strategy, mut status, reason) = match preferred {
        _ if conflicts => block("conflicting_goal_constraints"),
        _ if h.unknown_effects => block("reconcile_existing_effects_before_strategy_change"),
        _ if h.remaining_tokens == Some(0) => block("original_budget_exhausted"),
        _ if !missing.is_empty() && h.catalogue_complete => {
            block("required_capabilities_unavailable")
        }
        _ if !missing.is_empty() => degrade("discover_capabilities_before_execution"),
        "persistent_goal" if !h.can_persist_goal => block("persistent_goal_binding_required"),
        "plan_graph" if !h.can_plan_graph => block("existing_plan_graph_unavailable"),
        "multi_agent" if !delegate => degrade("delegation_capability_or_positive_benefit_missing"),
        _ => (preferred, "assessed", ""),
    };
    if !reason.is_empty() {
        reasons.push(reason.into());
    }
    if reason == "required_capabilities_unavailable" {
        let names = missing.into_iter().take(10).collect::<Vec<_>>().join(",");
        reasons.push(format!("unavailable_required_tools={names}"));
    }
    if !budget.is_empty() {
        (strategy, status) = ("safe_pause", "blocked");
        reasons.extend(budget);
    }
    (
        confidence,
        Some(level),
        (strategy, preferred, status),
        reasons,
    )
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn complexity_budget(
    checks: Vec<(String, Option<f64>, Option<f64>)>,
    reliable: bool,
) -> (Text, Vec<Text>, Vec<String>) {
    let mut errors = vec![];
    let mut statuses = Vec::with_capacity(checks.len());
    for (name, amount, limit) in checks {
        statuses.push(match amount.zip(limit) {
            None => "unknown",
            Some((a, b)) if a > b => {
                errors.push(format!("estimated_{name}_exceeds_original_limit"));
                "exceeded"
            }
            _ => "within_limit",
        });
    }
    let status = if !errors.is_empty() {
        "exceeded"
    } else if !reliable || statuses.contains(&"unknown") {
        "unknown"
    } else {
        "within_known_limits"
    };
    (status, statuses, errors)
}

// Model and cognitive routers accept only host assessments of the exact
// protocol, independent from a conservative floor used while gathering facts.
const MIN_CONFIDENCE: f64 = 0.6;
fn level<V: View>(value: &V) -> Option<usize> {
    match value.string()?.as_bytes() {
        [b'C', n @ b'0'..=b'5'] => Some((n - b'0') as usize),
        _ => None,
    }
}

pub trait Routing: Meter {
    fn fits(&self, limit: usize) -> Result<bool, Self::Error>;
    fn credible(&self, min: f64) -> Result<bool, Self::Error>;
}
impl Routing for &serde_json::Value {
    fn fits(&self, limit: usize) -> Result<bool, Self::Error> {
        Ok(self.as_str().is_some_and(|s| s.chars().count() <= limit))
    }
    fn credible(&self, min: f64) -> Result<bool, Self::Error> {
        Ok(self.as_f64().is_some_and(|v| (min..=1.).contains(&v)))
    }
}

pub fn route<V: Routing>(raw: &V, protocol: &str, policy: &str) -> Result<Option<usize>, V::Error> {
    let value = raw.field("level")?;
    let Some(number) = level(&value) else {
        return Ok(None);
    };
    let confidence = raw.field("confidence")?;
    let id = raw.field("run_id")?;
    let valid = raw.field("protocol")?.string() == Some(protocol)
        && raw.field("policy_version")?.string() == Some(policy)
        && raw.field("status")?.string() == Some("assessed")
        && raw.field("minimum_level")?.same(&value)?
        && id.fits(160)?
        && id.nonblank()?
        && raw
            .field("goal_digest")?
            .string()
            .is_some_and(crate::digest_text)
        && confidence.credible(MIN_CONFIDENCE)?;
    Ok(valid.then_some(number))
}

pub type Previous = Result<(Option<usize>, usize), Text>;
pub fn prior_level<V: crate::plan::Record>(
    previous: &V,
    protocol: &str,
    required: impl Fn(Text) -> Result<Option<V>, V::Error>,
) -> Result<Previous, V::Error> {
    if !previous.truthy()? {
        return Ok(Ok((None, 2)));
    }
    let invalid = Err("previous_assessment_level_invalid");
    if !previous.dictionary()? {
        return Ok(invalid);
    }
    let current = previous.field("level")?;
    let number = if current.truthy()? {
        level(&current)
    } else {
        level(&previous.field("minimum_level")?)
    };
    let Some(number) = number else {
        return Ok(invalid);
    };
    let floor = number.max(2);
    if current.is_null() && previous.field("source")?.string() == Some("awaiting_sdk_semantics") {
        return Ok(Ok((None, floor)));
    }
    let mismatch = Err("previous_assessment_identity_mismatch");
    let Some(scope) = required("scope")? else {
        return Ok(mismatch);
    };
    if !scope.dictionary()? || previous.field("protocol")?.string() != Some(protocol) {
        return Ok(mismatch);
    }
    let goal = previous.field("goal_digest")?;
    let Some(digest) = required("digest")? else {
        return Ok(mismatch);
    };
    if !goal.same(&digest)? || !previous.field("run_id")?.same(&scope.field("run_id")?)? {
        return Ok(mismatch);
    }
    Ok(Ok(((!current.is_null()).then_some(number), floor)))
}

#[cfg(feature = "python")]
impl Routing for Value<'_> {
    fn fits(&self, limit: usize) -> PyResult<bool> {
        Ok(self.is_instance_of::<PyString>() && self.len()? <= limit)
    }
    fn credible(&self, min: f64) -> PyResult<bool> {
        Ok(!self.is_instance_of::<PyBool>()
            && (self.is_instance_of::<PyInt>() || self.is_instance_of::<PyFloat>())
            && self.ge(min)?
            && self.le(1)?)
    }
}
#[cfg(feature = "python")]
#[pyfunction]
fn routing_level(raw: &Value<'_>, protocol: &str, policy: &str) -> PyResult<Option<usize>> {
    route(raw, protocol, policy)
}
#[cfg(feature = "python")]
#[pyfunction]
fn previous_complexity<'py>(
    previous: &Value<'py>,
    contract: &Row<'py>,
    protocol: &str,
) -> PyResult<(Option<usize>, usize)> {
    prior_level(previous, protocol, |key| {
        contract.as_any().get_item(key).map(Some)
    })?
    .map_err(PyValueError::new_err)
}

#[cfg(feature = "python")]
#[pyfunction]
fn complexity_receipts(
    calls: &Row<'_>,
    state: &Value<'_>,
    verified: &Value<'_>,
) -> PyResult<(usize, usize, bool, bool)> {
    let py = calls.py();
    let groups = PyDict::new(py);
    let (mut observed, mut unknown, mut waiting) = (0, false, false);
    for (id, call) in calls.iter() {
        let row = call.cast::<PyDict>()?.copy()?;
        if !row.contains(intern!(py, "call_id"))? {
            row.set_item(intern!(py, "call_id"), id)?;
        }
        let run = dict_field!(&row, "child_run_id");
        let task = dict_field!(&row, "child_task_id");
        let fingerprint = dict_field!(&row, "fingerprint");
        let group = if run.is_truthy()? && task.is_truthy()? && fingerprint.is_truthy()? {
            (run, task, fingerprint).into_pyobject(py)?
        } else {
            (dict_field!(&row, "call_id"),).into_pyobject(py)?
        };
        let previous = groups.get_item(&group)?;
        if previous.is_none() {
            let phase = dict_field!(&row, "state");
            phase.hash()?;
            observed += usize::from(!matches!(phase.extract::<&str>(), Ok("failed" | "skipped")));
        }
        let status = state.call1((&row,))?;
        let ok = verified.call1((&row,))?.is_truthy()?;
        if previous.is_none() || !ok {
            groups.set_item(group, ok)?;
        }
        unknown |= status.eq(intern!(py, "unknown"))?
            || (!ok && status.eq(intern!(py, "completed"))? && !flag(&row, "read_only", true)?);
        let receipt = dict_field!(&row, "receipt");
        if receipt.is_truthy()? {
            let phase = receipt.call_method1(intern!(py, "get"), (intern!(py, "status"),))?;
            phase.hash()?;
            waiting |= matches!(
                phase.extract::<&str>(),
                Ok("waiting_user" | "waiting_approval" | "running" | "queued")
            );
        }
    }
    let completed = groups
        .iter()
        .filter(|(_, v)| v.is(PyBool::new(py, true)))
        .count();
    Ok((observed, completed, unknown, waiting))
}

// Preserve the original rejection precedence. Validate both complete trial
// batches before comparing identities, and pass the same indexes to scoring.
#[cfg(feature = "python")]
#[pyfunction]
fn complexity_evaluation<'py>(
    dataset: &Value<'py>,
    baseline: &Value<'py>,
    candidate: &Value<'py>,
    validate: &Value<'py>,
) -> PyResult<Row<'py>> {
    let py = dataset.py();
    let indexed = |rows: &Value<'py>, key: &str| -> PyResult<Row<'py>> {
        let index = PyDict::new(py);
        let name = PyString::new(py, key);
        let rows = rows.cast::<PyList>()?;
        for row in rows.iter() {
            index.set_item(row.getattr(&name)?, row)?;
        }
        if index.len() != rows.len() {
            return Err(PyValueError::new_err(format!("duplicate_{key}")));
        }
        Ok(index)
    };
    let frozen = attr!(dataset, "cases");
    let cases = indexed(&frozen, "sample_id")?;
    for key in [
        "independent_case_id",
        "input_digest",
        "label_evidence_digest",
    ] {
        indexed(&frozen, key)?;
    }
    let trial = |batch: &Value<'py>| indexed(&validate.call1((batch,))?, "sample_id");
    let old = trial(baseline)?;
    let new = trial(candidate)?;
    let inventory = cases.call_method0("keys")?;
    if inventory.ne(old.call_method0("keys")?)? || inventory.ne(new.call_method0("keys")?)? {
        return Err(PyValueError::new_err("frozen_case_inventory_mismatch"));
    }
    let environment = |rows: &Row<'py>| -> PyResult<Value<'py>> {
        let values = rows.values();
        indexed(&values, "run_id")?;
        indexed(&values, "assessment_id")?;
        let first = values.get_item(0)?;
        let source = attr!(first, "source_sha");
        let policy = attr!(first, "policy_version");
        let environment = attr!(first, "environment_digest");
        let mut wrong_input = false;
        for (key, row) in rows.iter() {
            if attr!(row, "source_sha").ne(&source)?
                || attr!(row, "policy_version").ne(&policy)?
                || attr!(row, "environment_digest").ne(&environment)?
            {
                return Err(PyValueError::new_err("mixed_candidate_identity"));
            }
            let case = cases.as_any().get_item(key)?;
            wrong_input |= attr!(case, "input_digest").ne(attr!(row, "input_digest"))?;
        }
        if source.eq(attr!(dataset, "labeler_source_sha"))? {
            return Err(PyValueError::new_err(
                "independent_labeler_identity_required",
            ));
        }
        if wrong_input {
            return Err(PyValueError::new_err("frozen_input_mismatch"));
        }
        Ok(environment)
    };
    if environment(&old)?.ne(environment(&new)?)? {
        return Err(PyValueError::new_err("environment_mismatch"));
    }
    crate::evaluation::compare_complexity(
        &cases,
        &old,
        &new,
        attr!(dataset, "evidence_scope").eq("independent_live")?,
    )
}

// As in Codex prepare_agent_spawn_config, a suggestion is separate from
// dispatch. Advertising a shortcut additionally requires live host facts.
pub fn employee_ready<V: View>(meta: &V) -> Result<bool, V::Error> {
    let state = meta.field("task_complexity")?;
    Ok(!meta.field("task_complexity_reassessment")?.truthy()?
        && !meta.field("ai_cost_budget_exceeded")?.truthy()?
        && !state.field("status")?.equals("blocked")?)
}

#[cfg(feature = "python")]
#[pyfunction]
fn suggest_employee(
    meta: &Value<'_>,
    context_mode: &Value<'_>,
    stored_mode: &Value<'_>,
    facts: &Value<'_>,
) -> PyResult<bool> {
    use crate::dialogue::dialogue_mode;
    for mode in [context_mode, stored_mode] {
        let value = mode.string().unwrap_or("invalid");
        if !mode.is_none() && dialogue_mode("execute", value, "") != "execute" {
            return Ok(false);
        }
    }
    let employee = "employee.execute";
    let tools = facts.field("available_tools")?;
    let risk = facts.field("tool_risks")?.field(employee)?;
    if !employee_ready(meta)?
        || !facts.field("can_delegate")?.is_true()
        || tools.is_none()
        || !tools.contains(employee)?
        || !matches!(risk.string(), Some("low" | "medium"))
        || facts.field("unknown_effects")?.truthy()?
        || facts.field("external_wait")?.truthy()?
    {
        return Ok(false);
    }
    for key in ["remaining_cost_units", "remaining_active_seconds"] {
        let budget = facts.field(key)?;
        if !budget.is_none() && !budget.gt(0)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
fn complexity_write_advice(
    meta: &Value<'_>,
    action: (&str, &str),
    office: (&str, &str),
    named_plan: bool,
    context: &Value<'_>,
    valid_export: &Value<'_>,
    answers_digest: &Value<'_>,
) -> PyResult<Option<Text>> {
    let employee = action == ("employee", "execute");
    let export = action == ("excel_analysis", "export");
    if named_plan && (action == office || employee || export) {
        return Ok(Some("named_plan"));
    }
    if action == office || (employee && employee_ready(meta)?) {
        return Ok(None);
    }
    let current = meta.field("task_complexity")?;
    let status = current.field("status")?;
    let reassess = meta.field("task_complexity_reassessment")?.truthy()?;
    let initial = status.eq("unknown")? && !current.field("revision")?.truthy()? && !reassess;
    let planned = meta.field("runtime_hierarchy")?.truthy()?;
    if export
        && initial
        && !meta.field("ai_cost_budget_exceeded")?.truthy()?
        && !planned
        && !context.field("parent_run_id")?.truthy()?
        && valid_export.call0()?.is_true()
    {
        return Ok(None);
    }
    let strategy = current.field("strategy")?;
    let required = current.field("assessment")?.field("required_tools")?;
    if matches!(status.string(), Some("unknown" | "blocked"))
        || current.field("reassessment_required")?.truthy()?
        || reassess
        || current
            .field("answers_digest")?
            .ne(answers_digest.call0()?)?
        || strategy.eq("direct_answer")?
        || !required.truthy()?
        || !required.contains(format!("{}.{}", action.0, action.1))?
    {
        let desktop = initial && action == ("desktop_automation", "computer_execute");
        return Ok(Some(if desktop { "desktop" } else { "assessment" }));
    }
    Ok((strategy.eq("plan_graph")? && !planned).then_some("plan"))
}

pub const MAX_ASSESSMENTS: usize = 32;

// The goal id in Codex state/runtime/goals.rs is a write precondition.
// XCAGI also binds the revision to the original run and its committed event.
pub fn assessment_revision<V: Meter>(
    old: &V,
    current: &V,
    events: usize,
) -> Result<Option<usize>, V::Error> {
    let Some(n) = current.field("revision")?.bounded(MAX_ASSESSMENTS) else {
        return Ok(None);
    };
    let valid = if n == 0 {
        old.is_null()
            && events == 0
            && current.field("status")?.equals("unknown")?
            && current.field("level")?.is_null()
            && current.field("source")?.equals("awaiting_sdk_semantics")?
            && current.get("assessment_id")?.is_none()
    } else {
        events == 1
            && old
                .get("revision")?
                .map_or(Some(0), |v| v.bounded(MAX_ASSESSMENTS))
                == Some(n - 1)
    };
    Ok(valid.then_some(n))
}

#[cfg(feature = "python")]
fn valid_config(config: &Value<'_>, protocol: &Value<'_>) -> PyResult<bool> {
    let Ok(row) = config.cast::<PyDict>() else {
        return Ok(false);
    };
    if !config.field("enabled")?.is_exact_instance_of::<PyBool>()
        || config.field("protocol")?.ne(protocol)?
    {
        return Ok(false);
    }
    let caps = config.get("model_capacities")?;
    if row.len() != 2 + usize::from(caps.is_some()) {
        return Ok(false);
    }
    if let Some(caps) = caps {
        let Ok(capacities) = caps.cast::<PyDict>() else {
            return Ok(false);
        };
        for (name, amount) in capacities {
            if !matches!(name.string(), Some("context_window" | "max_output_tokens"))
                || !matches!(amount.bounded(10_000_000), Some(1..))
            {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
fn check_complexity_commit<'py>(
    run: &Value<'py>,
    previous: &Value<'py>,
    added: &Bound<'py, PyList>,
    protocol: &Value<'py>,
    goal: &Value<'py>,
    digest: &Value<'py>,
) -> PyResult<()> {
    let meta = attr!(run, "metadata");
    let prior = attr!(previous, "metadata");
    let config = meta.field("task_complexity_config")?;
    let saved = prior.field("task_complexity_config")?;
    // Python compares True == 1. Preserve legacy configurations verbatim but
    // never accept a change of scalar type as an unchanged frozen setting.
    let invalid_config = if saved.is_none() {
        !config.is_none() && !valid_config(&config, protocol)?
    } else {
        config.ne(&saved)?
            || (!(config.is(&saved)
                || valid_config(&config, protocol)? && valid_config(&saved, protocol)?)
                && digest.call1((&config,))?.ne(digest.call1((&saved,))?)?)
    };
    if invalid_config {
        return Err(PyValueError::new_err(
            "task complexity configuration is frozen",
        ));
    }
    let (mut assessments, mut feedbacks) = (Vec::new(), Vec::new());
    for e in added.iter() {
        match attr!(e, "event_type").string() {
            Some("runtime.complexity.assessed") => assessments.push(e),
            Some("runtime.complexity.feedback") => feedbacks.push(e),
            _ => return Err(PyValueError::new_err("unknown task complexity observation")),
        }
    }
    let current = meta.field("task_complexity")?;
    let old = prior.field("task_complexity")?;
    let id = attr!(run, "run_id");
    let data = |e: &Value<'py>| -> PyResult<_> {
        Ok(if attr!(e, "run_id").eq(&id)? {
            attr!(e, "data")
        } else {
            e.null()
        })
    };
    let without = |row: &Value<'py>, key: &str| -> PyResult<_> {
        let body = row.cast::<PyDict>()?.copy()?;
        if body.contains(key)? {
            body.del_item(key)?;
        }
        Ok(body)
    };
    if current.ne(&old)?
        || !current
            .field("revision")?
            .get_type()
            .is(old.field("revision")?.get_type())
    {
        let identity = goal.call1((run,))?;
        if !current.is_object()
            || current.field("protocol")?.ne(protocol)?
            || current.field("run_id")?.ne(&id)?
            || current.field("goal_digest")?.ne(&identity)?
            || (!prior.field("runtime_goal_contract")?.is_none()
                && goal.call1((previous,))?.ne(&identity)?)
            || !current.field("revision")?.integer()
            || !config.field("enabled")?.is_true()
        {
            return Err(PyValueError::new_err(
                "task complexity assessment identity is invalid",
            ));
        }
        let bad = || {
            PyValueError::new_err("task complexity revision requires its original assessment event")
        };
        let revision = assessment_revision(&old, &current, assessments.len())?.ok_or_else(bad)?;
        if revision > 0 {
            let submitted = data(&assessments[0])?.field("assessment")?;
            let body = (&id, identity, revision, without(&current, "assessment_id")?);
            if submitted.ne(&current)?
                || !submitted.field("revision")?.integer()
                || current.field("assessment_id")?.ne(digest.call1((body,))?)?
            {
                return Err(bad());
            }
        }
    } else if !assessments.is_empty() {
        return Err(PyValueError::new_err(
            "task complexity event has no new assessment",
        ));
    }
    let feedback = meta.field("task_complexity_feedback")?;
    let previous_feedback = prior.field("task_complexity_feedback")?;
    if feedback.ne(&previous_feedback)?
        || feedback.field("exported")?.is_true() != previous_feedback.field("exported")?.is_true()
    {
        let bad = || {
            PyValueError::new_err("task complexity feedback requires its original evidence event")
        };
        if feedbacks.len() != 1
            || !current.is_object()
            || !feedback.field("status")?.eq("observed")?
            || !feedback.field("exported")?.is_true()
        {
            return Err(bad());
        }
        let event = data(&feedbacks[0])?;
        for key in ["run_id", "goal_digest", "assessment_id"] {
            if feedback.field(key)?.ne(current.field(key)?)? {
                return Err(bad());
            }
        }
        if !event.is_object()
            || event.field("sample_id")?.ne(feedback.field("sample_id")?)?
            || event
                .field("evidence_digest")?
                .ne(digest.call1((without(&feedback, "exported")?,))?)?
        {
            return Err(bad());
        }
    } else if !feedbacks.is_empty() {
        return Err(PyValueError::new_err(
            "task complexity event has no new feedback",
        ));
    }
    Ok(())
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add(
        "COMPLEXITY_STRATEGIES",
        pyo3::types::PyTuple::new(m.py(), STRATEGIES)?,
    )?;
    m.add("MAX_ASSESSMENTS", MAX_ASSESSMENTS)?;
    m.add_function(wrap_pyfunction!(check_complexity_commit, m)?)?;
    m.add_function(wrap_pyfunction!(routing_level, m)?)?;
    m.add_function(wrap_pyfunction!(previous_complexity, m)?)?;
    m.add_function(wrap_pyfunction!(complexity_receipts, m)?)?;
    m.add_function(wrap_pyfunction!(suggest_employee, m)?)?;
    m.add_function(wrap_pyfunction!(complexity_write_advice, m)?)?;
    m.add_function(wrap_pyfunction!(complexity_evaluation, m)?)?;
    m.add_function(wrap_pyfunction!(complexity_budget, m)?)?;
    m.add_function(wrap_pyfunction!(complexity_advice, m)?)
}

#[test]
fn authority_and_budget_are_independent() {
    let a = Assessment {
        intent: "execution".into(),
        explicit_goals: vec![Quote {
            source_id: "history:1".into(),
            source_excerpt: "write".into(),
        }],
        confidence: 1.,
        ..Default::default()
    };
    let budget = complexity_budget(vec![("tokens".into(), Some(1.), None)], true);
    assert_eq!(budget.0, "unknown");
    let advice = complexity_advice(
        a,
        Host::default(),
        Scores::new(),
        HashMap::from([("history:1".into(), "write".into())]),
        (false, 0, false, None),
        budget.2,
    );
    assert_eq!(advice.1, None);
    assert_eq!(
        advice.3[0],
        "historical_context_cannot_authorize_new_actions"
    );
}
