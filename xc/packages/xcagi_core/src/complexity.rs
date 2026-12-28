//! Source-bound C0–C5 advice. As in Codex context_window, an unknown limit
//! is distinct from zero. A strategy never reserves a worker or grants a tool.
use pyo3::prelude::*;
use std::collections::{BTreeSet, HashMap};

type Text = &'static str;
const STRATEGIES: [Text; 6] = [
    "direct_answer",
    "single_tool",
    "single_agent",
    "plan_graph",
    "multi_agent",
    "persistent_goal",
];

#[derive(FromPyObject)]
struct Quote {
    source_id: String,
    source_excerpt: String,
}
#[derive(FromPyObject)]
struct Goal {
    requested: bool,
    evidence: Vec<String>,
}
#[derive(FromPyObject)]
struct Collaboration {
    needed: bool,
    benefit: f64,
    cost: f64,
}
#[derive(FromPyObject)]
struct Assessment {
    intent: String,
    explicit_goals: Vec<Quote>,
    implicit_prerequisites: Vec<Quote>,
    constraints: Vec<Quote>,
    required_tools: Vec<String>,
    persistent_goal: Goal,
    collaboration: Collaboration,
    confidence: f64,
}
#[derive(FromPyObject)]
struct Host {
    catalogue_complete: bool,
    available_tools: Vec<String>,
    plan_nodes: usize,
    plan_edges: usize,
    critical_path: usize,
    observed_tool_calls: usize,
    completed_tool_calls: usize,
    external_wait: bool,
    unknown_effects: bool,
    can_delegate: bool,
    can_plan_graph: bool,
    can_persist_goal: bool,
    remaining_tokens: Option<u32>,
    data_sources: usize,
    data_formats: Vec<String>,
    data_bytes: u64,
    data_coverage_complete: bool,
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

type Scores = HashMap<String, (Option<u8>, f64)>;
fn classify(a: &Assessment, h: &Host, d: &Scores, edges: usize, plan_only: bool) -> usize {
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
        || d.values().any(|v| v.0 >= Some(2))
    {
        2
    } else {
        usize::from(a.intent == "execution" || tools > 0)
    }
}

type Advice = (f64, Option<usize>, (Text, Text, Text), Vec<String>);
#[pyfunction]
fn complexity_advice(
    a: Assessment,
    h: Host,
    d: Scores,
    sources: HashMap<String, String>,
    bounds: (bool, usize, bool, Option<usize>),
    budget: Vec<String>,
) -> Advice {
    let (plan_only, edges, conflicts, old) = bounds;
    let mut reasons = source_errors(&a, sources);
    let confidence = d.values().fold(a.confidence, |c, v| c.min(v.1));
    if reasons.is_empty()
        && (confidence < 0.6 || !h.data_coverage_complete || d.values().any(|v| v.0.is_none()))
    {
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
    let mut level = classify(&a, &h, &d, edges, plan_only);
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

#[pyfunction]
fn complexity_budget(
    checks: Vec<(String, Option<f64>, Option<f64>)>,
    reliable: bool,
) -> (Text, Vec<Text>, Vec<String>) {
    let mut errors = vec![];
    let mut statuses = vec![];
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

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add(
        "COMPLEXITY_STRATEGIES",
        pyo3::types::PyTuple::new(m.py(), STRATEGIES)?,
    )?;
    m.add_function(wrap_pyfunction!(complexity_budget, m)?)?;
    m.add_function(wrap_pyfunction!(complexity_advice, m)?)
}
