//! XCAGI's bounded host decision. Scoring never authorizes an execution.
pub mod feedback;
use crate::{plan::PlanGraph, recovery::blank, time_budget::duration};
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{IntoPyDict, PyBool, PyBoolMethods, PyDict, PyFloat, PyInt, PyList, PyString},
};
use std::collections::{BTreeMap, HashMap, HashSet};

/// Bounds and the dominance vector follow WEIGHTS, independent of signal order.
pub struct Score {
    pub lower: f64,
    pub upper: f64,
    pub confidence: f64,
    pub vector: [f64; 9],
    pub point: Option<f64>,
    pub unknown: Vec<&'static str>,
}

#[cfg(feature = "python")]
type Dict<'py> = Bound<'py, PyDict>;

pub const WEIGHTS: [(&str, f64); 9] = [
    ("quality", 0.25),
    ("success", 0.20),
    ("risk", 0.15),
    ("cost", 0.10),
    ("time", 0.10),
    ("recovery", 0.05),
    ("resource", 0.05),
    ("reuse", 0.05),
    ("adaptability", 0.05),
];

#[cfg(feature = "python")]
#[pyfunction]
fn candidate_score<'py>(signals: Dict<'py>, weights: Dict<'py>) -> PyResult<Dict<'py>> {
    let result = PyDict::new(signals.py());
    project_score(signals, &weights, &result)?;
    Ok(result)
}

// Decimal midpoint products can round onto a tie. Only these require the
// decimal formatter to recover which side of the boundary the input was on.
fn rounded(x: f64) -> f64 {
    let scaled = x * 1e9;
    if scaled.fract().abs() == 0.5 {
        return format!("{x:.9}").parse().expect("formatted decimal");
    }
    scaled.round() / 1e9
}

/// One entry per canonical dimension: (value, confidence, weight).
/// The ordinal of each observed value preserves the original sum order.
pub type Observation = (Option<f64>, f64, f64);
pub fn score(observations: [Observation; 9], accurate: bool) -> Score {
    ordered_score(observations, 0..9, accurate)
}
fn ordered_score(
    observations: [Observation; 9],
    order: impl Iterator<Item = usize>,
    accurate: bool,
) -> Score {
    let mut low = [[0.; 2]; 9];
    let mut high = low;
    let mut point = low;
    let mut confidence = low;
    let mut vector = [0.; 9];
    let mut unknown = Vec::new();
    let mut n = 0;
    for i in order {
        if let (Some(value), c, w) = observations[i] {
            point[n][1] = w * value;
            confidence[n][1] = w * c;
            n += 1;
        }
    }
    for (i, (v, c, w)) in observations.into_iter().enumerate() {
        if v.is_none() {
            unknown.push(WEIGHTS[i].0);
        }
        let error = 1. - c;
        let lower = (v.unwrap_or(0.) - error).max(0.);
        low[i][1] = w * lower;
        high[i][1] = w * (v.unwrap_or(1.) + error).min(1.);
        vector[i] = rounded(lower);
    }
    let sum = |values: &[[f64; 2]]| rounded(duration(values, accurate));
    unknown.sort_unstable();
    Score {
        lower: sum(&low),
        upper: sum(&high),
        confidence: sum(&confidence[..n]),
        vector,
        point: unknown.is_empty().then(|| sum(&point)),
        unknown,
    }
}

#[cfg(feature = "python")]
fn project_score(signals: Dict<'_>, weights: &Dict<'_>, out: &Dict<'_>) -> PyResult<Score> {
    let py = signals.py();
    let mut samples = [(None, 0., 0.); 9];
    let mut order = [0; 9];
    let mut values: [Option<_>; 9] = Default::default();
    for (n, (key, s)) in signals.iter().enumerate() {
        let name = key.extract::<String>()?;
        let i = WEIGHTS
            .iter()
            .position(|(k, _)| *k == name)
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err(name))?;
        let value = s.getattr(pyo3::intern!(py, "value"))?.extract()?;
        let c = s.getattr(pyo3::intern!(py, "confidence"))?.extract()?;
        let w = weights.as_any().get_item(&key)?.extract()?;
        *order
            .get_mut(n)
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err(key.unbind()))? = i;
        samples[i] = (value, c, w);
        values[i] = Some(s.getattr(pyo3::intern!(py, "source"))?);
    }
    let sources = PyDict::new(py);
    for (i, (key, _)) in WEIGHTS.iter().enumerate() {
        if let Some(source) = values[i].take() {
            sources.set_item(key, source)?;
        } else {
            sources.set_item(key, "unknown")?;
            samples[i].2 = weights.as_any().get_item(key)?.extract()?;
        }
    }
    let result = ordered_score(
        samples,
        order.into_iter().take(signals.len()),
        py.version_info().minor >= 12,
    );
    let lower_dimensions = WEIGHTS
        .map(|(k, _)| k)
        .into_iter()
        .zip(result.vector)
        .into_py_dict(py)?;
    out.set_item(
        "uncertainty_method",
        "policy_band_not_statistical_confidence_interval",
    )?;
    out.set_item("lower", result.lower)?;
    out.set_item("upper", result.upper)?;
    out.set_item("point", result.point)?;
    out.set_item("confidence", result.confidence)?;
    out.set_item("unknown_dimensions", &result.unknown)?;
    out.set_item("lower_dimensions", lower_dimensions)?;
    out.set_item("evidence_sources", sources)?;
    Ok(result)
}

#[derive(Default)]
#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct Node {
    pub duration_ms: i64,
    pub release_ms: i64,
    pub node_id: String,
    pub depends_on: Vec<String>,
    pub resources: HashMap<String, u32>,
}

// Codex tools/parallel.rs gates shared versus exclusive calls. Candidate
// revisions here still run on one original worker, even across disjoint tools.
pub type ScheduleBound = (Vec<(u64, Vec<String>)>, u64);
#[cfg_attr(feature = "python", pyfunction)]
pub fn selection_schedule(rows: Vec<(f64, Vec<String>)>, limit: u64) -> Option<ScheduleBound> {
    let mut total = 0_u64;
    let mut schedule = Vec::with_capacity(rows.len());
    for (seconds, locks) in rows {
        let ms = (seconds * 1000.0).ceil();
        if !ms.is_finite() || ms <= 0.0 || ms > limit as f64 {
            return None;
        }
        total = total.saturating_add(ms as u64);
        let mut resources = vec!["original_worker".to_string()];
        resources.extend(locks.into_iter().map(|key| format!("exclusive:{key}")));
        schedule.push((ms as u64, resources));
    }
    Some((schedule, total))
}

fn shape(nodes: &[Node], capacities: &HashMap<String, u32>) -> Result<(), &'static str> {
    let ids: HashMap<_, _> = nodes.iter().map(|n| &n.node_id).zip(0..).collect();
    if ids.len() != nodes.len() {
        return Err("duplicate schedule node");
    }
    let mut graph = PlanGraph::new(nodes.len());
    for (i, node) in nodes.iter().enumerate() {
        for parent in &node.depends_on {
            graph.depend(i, *ids.get(parent).ok_or("dangling schedule dependency")?);
        }
    }
    if nodes
        .iter()
        .flat_map(|n| n.resources.keys())
        .any(|k| !capacities.contains_key(k))
    {
        return Err("resource capacity is unknown");
    }
    graph.order().map(|_| ()).map_err(|_| "cyclic schedule")
}

#[derive(Default)]
#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct Row {
    pub candidate_id: String,
    pub fingerprint: String,
    pub constraint_status: String,
    pub rejection_reasons: Vec<String>,
    pub cost_units: u64,
    pub duration_ms: u64,
    pub schedule_nodes: Vec<Node>,
    pub resource_capacities: HashMap<String, u32>,
}

// Check the original resource demands even if the solver claims optimality.
// Coalesce ends and starts at the same timestamp before testing the capacity.
fn schedule_valid(row: &Row, schedule: HashMap<String, [i64; 2]>, deadline: i64) -> bool {
    if schedule.len() != row.schedule_nodes.len() {
        return false;
    }
    let mut changes: HashMap<_, BTreeMap<i64, i64>> = HashMap::new();
    for node in &row.schedule_nodes {
        let Some(&[start, end]) = schedule.get(&node.node_id) else {
            return false;
        };
        if start < node.release_ms
            || end > deadline
            || end.checked_sub(start) != Some(node.duration_ms)
            || node
                .depends_on
                .iter()
                .any(|p| schedule.get(p).is_none_or(|t| t[1] > start))
        {
            return false;
        }
        for (key, &amount) in &node.resources {
            let events = changes.entry(key).or_default();
            *events.entry(start).or_default() += i64::from(amount);
            *events.entry(end).or_default() -= i64::from(amount);
        }
    }
    changes.into_iter().all(|(key, events)| {
        let Some(cap) = row.resource_capacities.get(key) else {
            return false;
        };
        let mut used = 0;
        events.into_values().all(|n| {
            used += n;
            used <= i64::from(*cap)
        })
    })
}

#[cfg(feature = "python")]
type Solution<'p> = (String, Option<String>, Dict<'p>, String, Dict<'p>);
const UNCERTAIN: [&str; 3] = [
    "hard_constraints_unknown",
    "insufficient_confidence",
    "resource capacity is unknown",
];
#[derive(Default)]
pub struct Policy {
    pub budget_units: u64,
    pub deadline_ms: u64,
    pub minimum_confidence: f64,
    pub switch_cost: f64,
    pub switch_margin: f64,
}

#[derive(Default)]
pub struct Ranking {
    pub rejected: BTreeMap<String, Vec<String>>,
    pub front: Vec<String>,
    valid: BTreeMap<String, (Row, Score)>,
    blocked: Vec<String>,
    best: Option<String>,
    unknown: bool,
    deadline: i64,
    objective: std::cell::OnceCell<HashMap<String, i64>>,
}
pub enum Choice<'a> {
    Rejected(&'static str, &'static str),
    Enumerated(Option<String>),
    Solve(&'a HashMap<String, i64>),
}

pub fn identities<T>(
    ids: &HashSet<String>,
    count: usize,
    original: &HashMap<String, T>,
    current: Option<&str>,
) -> bool {
    ids.len() == count
        && ids.iter().all(|id| original.contains_key(id))
        && current.is_none_or(|id| ids.contains(id))
}

pub fn rank(mut ranked: Vec<(Row, Score)>, current: Option<&str>, policy: Policy) -> Ranking {
    // Preserve input order in the report, canonical ID order for ties.
    ranked.sort_unstable_by(|a, b| a.0.candidate_id.cmp(&b.0.candidate_id));
    let mut seen = HashMap::new();
    let mut result = Ranking {
        deadline: policy.deadline_ms as i64,
        ..Ranking::default()
    };
    let valid = &mut result.valid;
    for (mut row, score) in ranked {
        let id = &row.candidate_id;
        let mut reasons = std::mem::take(&mut row.rejection_reasons);
        let status = row.constraint_status.as_str();
        if status != "FEASIBLE" {
            reasons.push(format!("hard_constraints_{}", status.to_lowercase()));
        }
        if row.cost_units > policy.budget_units {
            reasons.push("budget_exceeded".into());
        }
        if row.schedule_nodes.is_empty() && row.duration_ms > policy.deadline_ms {
            reasons.push("deadline_exceeded".into());
        }
        if score.confidence < policy.minimum_confidence {
            reasons.push("insufficient_confidence".into());
        }
        if let Err(error) = shape(&row.schedule_nodes, &row.resource_capacities) {
            reasons.push(error.into());
        }
        if let Some(first) = seen.get(&row.fingerprint) {
            reasons.push(format!("duplicate_of:{first}"));
        }
        if reasons.is_empty() {
            seen.insert(row.fingerprint.clone(), id.clone());
            valid.insert(id.clone(), (row, score));
        } else {
            result.unknown |=
                status != "INFEASIBLE" && reasons.iter().any(|s| UNCERTAIN.contains(&s.as_str()));
            result.rejected.insert(row.candidate_id, reasons);
        }
    }
    let active = current.and_then(|id| valid.get(id));
    let mut max = f64::NEG_INFINITY;
    for (id, (_, score)) in valid.iter() {
        let v = &score.vector;
        let dominates = |other: &[f64; 9]| other != v && other.iter().zip(v).all(|(a, b)| a >= b);
        if !valid.values().any(|(_, other)| dominates(&other.vector)) {
            result.front.push(id.clone());
        }
        if current != Some(id)
            && active.is_some_and(|(_, previous)| {
                score.lower <= previous.upper + policy.switch_cost + policy.switch_margin
            })
        {
            result.blocked.push(id.clone());
        }
        if score.lower > max {
            max = score.lower;
            result.best = Some(id.clone());
        }
    }

    result
}

impl Ranking {
    pub fn eligible(&self) -> impl ExactSizeIterator<Item = &String> {
        self.valid.keys()
    }
    pub fn choose(&self, solver: &str) -> Choice<'_> {
        if self.valid.is_empty() {
            let status = if self.unknown {
                "UNKNOWN"
            } else {
                "INFEASIBLE"
            };
            return Choice::Rejected(status, "no_eligible_candidate");
        }
        let complex = self
            .valid
            .values()
            .any(|(row, ..)| !row.schedule_nodes.is_empty());
        if complex && solver == "enumeration" {
            return Choice::Rejected("UNKNOWN", "constraint_solver_required");
        }
        if !complex && solver != "cp_sat" {
            return Choice::Enumerated(self.best.clone());
        }
        // Dominated candidates can still be the only schedulable plans.
        Choice::Solve(self.objective.get_or_init(|| {
            self.valid
                .iter()
                .enumerate()
                .map(|(i, (k, (_, score)))| {
                    let value = (score.lower * 1e6).round_ties_even() as i64;
                    (k.clone(), value * (self.valid.len() as i64 + 1) - i as i64)
                })
                .collect()
        }))
    }
    pub fn proof_error<E>(
        &self,
        id: &str,
        status: &str,
        schedule: impl FnOnce() -> Result<HashMap<String, [i64; 2]>, E>,
        actual: impl FnOnce() -> Result<f64, E>,
    ) -> Result<Violation, E> {
        let Some((row, ..)) = self
            .valid
            .get(id)
            .filter(|_| matches!(status, "OPTIMAL" | "FEASIBLE"))
        else {
            return Ok(Some("solver_selection_mismatch"));
        };
        if !schedule_valid(row, schedule()?, self.deadline) {
            return Ok(Some("solver_schedule_mismatch"));
        }
        let actual = actual()?;
        Ok((!actual.is_finite()
            || self
                .objective
                .get()
                .and_then(|m| m.get(id))
                .is_none_or(|v| (actual - *v as f64).abs() > 0.01))
        .then_some("solver_objective_mismatch"))
    }
    pub fn blocked(&self, selected: Option<&String>) -> bool {
        selected.is_some_and(|k| self.blocked.contains(k))
    }
}

// Only the host's CP-SAT adapter constructs an OR-Tools model. Both paths
// enforce the same current-plan switch margin after checking feasibility.
#[cfg(feature = "python")]
#[pyfunction]
fn select_plans<'py>(
    report: Dict<'py>,
    ids: HashSet<String>,
    evaluations: Vec<Bound<'py, PyAny>>,
    policy: Bound<'py, PyAny>,
    solve: Bound<'py, PyAny>,
) -> PyResult<()> {
    let py = report.py();
    let current: Option<String> = policy.getattr("current_candidate_id")?.extract()?;
    let finish = |status: &str, reason: &str| {
        report.set_item("status", status)?;
        report.set_item("reason", reason)
    };
    let mut original = HashMap::new();
    for obj in &evaluations {
        let id = obj.getattr("candidate_id")?.extract::<String>()?;
        original.insert(id, obj);
    }
    if !identities(&ids, evaluations.len(), &original, current.as_deref()) {
        return finish("MODEL_INVALID", "evaluation_identity_mismatch");
    }
    let weights = policy.getattr("weights")?.cast_into::<PyDict>()?;
    let scores = PyDict::new(py);
    let mut ranked = Vec::with_capacity(ids.len());
    for obj in &evaluations {
        let row = obj.extract::<Row>()?;
        let projection = PyDict::new(py);
        let score = project_score(obj.getattr("signals")?.cast_into()?, &weights, &projection)?;
        scores.set_item(&row.candidate_id, projection)?;
        ranked.push((row, score));
    }

    let ranking = rank(
        ranked,
        current.as_deref(),
        Policy {
            budget_units: policy.getattr("budget_units")?.extract()?,
            deadline_ms: policy.getattr("deadline_ms")?.extract()?,
            minimum_confidence: policy.getattr("minimum_confidence")?.extract()?,
            switch_cost: policy.getattr("switch_cost")?.extract()?,
            switch_margin: policy.getattr("switch_margin")?.extract()?,
        },
    );
    report.set_item("scores", &scores)?;
    report.set_item("rejected", &ranking.rejected)?;
    report.set_item("pareto_candidate_ids", &ranking.front)?;
    let solver = if ranking.valid.is_empty() {
        String::new()
    } else {
        policy.getattr("solver")?.extract()?
    };
    let selected = match ranking.choose(&solver) {
        Choice::Rejected(status, reason) => return finish(status, reason),
        Choice::Enumerated(best) => {
            finish("OPTIMAL", "finite_candidate_enumeration")?;
            best
        }
        Choice::Solve(objective) => {
            let rows = PyList::new(py, ranking.eligible().map(|k| original[k]))?;
            let (status, selected, schedule, reason, proof): Solution =
                solve.call1((rows, objective, &policy))?.extract()?;
            report.set_item("solver", "ortools_cp_sat")?;
            report.set_item("objective_precision", 1e-6)?;
            report.set_item("solver_proof", &proof)?;
            if let Some(id) = &selected {
                if let Some(reason) = ranking.proof_error(
                    id,
                    &status,
                    || schedule.extract(),
                    || proof.as_any().get_item("objective_value")?.extract(),
                )? {
                    return finish("MODEL_INVALID", reason);
                }
            }
            report.set_item("schedule", schedule)?;
            finish(&status, &reason)?;
            selected
        }
    };
    if ranking.blocked(selected.as_ref()) {
        report.set_item("schedule", PyDict::new(py))?;
        report.set_item("continue_candidate_id", current)?;
        return finish("UNKNOWN", "switch_gain_not_established");
    }
    report.set_item("selected_candidate_id", selected)
}

pub type ForecastInput = (String, Option<f64>, String, u64, u64);

/// Model estimates and historical observations have different provenance.
/// Scenarios use the host baseline weights and never credit a verified effect.
#[cfg_attr(feature = "python", pyfunction)]
pub fn selection_projection(rows: Vec<ForecastInput>, selected: Option<&str>) -> String {
    use serde_json::json;
    let mut forecasts = serde_json::Map::new();
    for (id, value, source, cost, duration) in rows {
        let source = match source.as_str() {
            "model_estimate" => "model",
            "measured" => "historical",
            _ => "unknown",
        };
        forecasts.insert(id, json!({
            "success_probability": {"value":value,"source":source,"scope":"verified_selected_revision_effects"},
            "cost_units": {"value":cost,"source":"host","scope":"selected_revision_tool_calls",
                "bound":"catalogue_floor_or_model_estimate"},
            "duration_ms": {"value":duration,"source":"host","scope":"selected_revision_call_makespan",
                "bound":"single_attempt_catalogue_bound_excluding_queue_and_retries"}
        }));
    }
    let mut weights = serde_json::Map::from_iter(WEIGHTS.map(|(k, v)| (k.to_owned(), json!(v))));
    weights.insert("quality".into(), json!(0.20));
    weights.insert("time".into(), json!(0.15));
    json!([[
        {"name":"duration_x2","duration_multiplier":2.0},
        {"name":"cost_x2","cost_multiplier":2.0},
        {"name":"original_worker_unavailable","unavailable_resources":["original_worker"]},
        {"name":"selected_candidate_failure","failed_candidates":selected.filter(|id| !id.is_empty()).into_iter().collect::<Vec<_>>()},
        {"name":"time_priority_sensitivity","weights":weights}
    ],forecasts]).to_string()
}

pub type Signal = (&'static str, f64, &'static str, f64);
pub type Estimate = Option<(f64, f64)>;

#[derive(Debug)]
pub struct UnknownRisk(pub String);
#[cfg(feature = "python")]
impl From<UnknownRisk> for PyErr {
    fn from(level: UnknownRisk) -> Self {
        pyo3::exceptions::PyKeyError::new_err(level.0)
    }
}

// A single non-repeatable write limits recovery, regardless of extra reads.
#[cfg_attr(feature = "python", pyfunction(name = "selection_signals"))]
pub fn signals(
    verdict: (bool, Vec<String>, Option<f64>, f64),
    review: (bool, f64),
    tools: Vec<(String, bool)>,
    limits: [(usize, usize); 3],
    estimates: [Estimate; 2],
    history: (usize, usize),
) -> Result<(&'static str, Vec<Signal>), UnknownRisk> {
    let (violations, coverage, quality, confidence) = verdict;
    if violations || coverage.iter().any(|item| item == "uncovered") {
        return Ok(("INFEASIBLE", vec![]));
    }
    let complete = !coverage.is_empty()
        && coverage
            .iter()
            .all(|item| matches!(item.as_str(), "covered" | "not_applicable"));
    let Some(value) = quality.filter(|_| review.0 && complete && confidence >= review.1) else {
        return Ok(("UNKNOWN", vec![]));
    };
    let mut risk: f64 = if tools.is_empty() { 1. } else { 0. };
    let mut safe = !tools.is_empty();
    for (level, repeatable) in &tools {
        risk = risk.max(match level.as_str() {
            "low" => 0.2,
            "medium" => 0.6,
            "high" => 1.,
            _ => return Err(UnknownRisk(level.clone())),
        });
        safe &= repeatable;
    }
    let [cost, time, reuse] = limits.map(|(n, d)| n as f64 / d.max(1) as f64);
    let mut signals = vec![
        ("quality", value, "independent_review", confidence.min(0.8)),
        ("risk", 1. - risk, "catalog", 1.),
        ("cost", 1. - cost.min(1.), "catalog", 0.5),
        ("time", 1. - time.min(1.), "catalog", 0.5),
        ("recovery", f64::from(safe), "catalog", 0.9),
        ("resource", 1. / tools.len().max(1) as f64, "catalog", 0.5),
        ("reuse", reuse, "measured", 1.),
    ];
    for (key, estimate) in ["success", "adaptability"].into_iter().zip(estimates) {
        if key == "success" && history.1 >= 5 {
            let count = history.1 as f64;
            signals.push((
                key,
                history.0 as f64 / count,
                "measured",
                (count / (count + 5.)).min(0.8),
            ));
        } else if let Some((value, confidence)) = estimate {
            signals.push((key, value, "model_estimate", confidence.min(0.35)));
        }
    }
    Ok(("FEASIBLE", signals))
}

pub type Stress = (u64, u64, Vec<u64>, [Option<f64>; 2]);
#[cfg_attr(feature = "python", pyfunction)]
pub fn stress_plan(factors: (f64, f64), data: Stress) -> Stress {
    let (cost, time) = factors;
    let (units, ms, nodes, [expense, delay]) = data;
    let scale = |n: u64| (n as f64 * time).ceil() as u64;
    let benefit = |v: Option<f64>, factor: f64| {
        v.filter(|_| factor != 1.)
            .map(|x| (1. - (1. - x) * factor).clamp(0., 1.))
    };
    let scaled = [benefit(expense, cost), benefit(delay, time)];
    (
        (units as f64 * cost).ceil() as u64,
        scale(ms),
        nodes.into_iter().map(scale).collect(),
        scaled,
    )
}

pub type Goal = (String, String, String);
/// Augment a distinct satisfied goal per obligation, without recursion on review length.
#[cfg_attr(feature = "python", pyfunction)]
pub fn uncovered_goals(items: Vec<Goal>, goals: Vec<Goal>) -> Vec<usize> {
    let mut owners = vec![None; goals.len()];
    let mut errors = Vec::new();
    'next: for i in 0..items.len() {
        let mut stack = vec![(i, None)];
        let mut parents = HashMap::new();
        while let Some((index, prior)) = stack.pop() {
            let (source, kind, text) = &items[index];
            for (j, (id, k, quote)) in goals.iter().enumerate() {
                if source != id || kind != k || parents.contains_key(&j) || !quote.contains(text) {
                    continue;
                }
                parents.insert(j, (index, prior));
                if let Some(old) = owners[j] {
                    stack.push((old, Some(j)));
                } else {
                    let mut slot = Some(j);
                    while let Some(g) = slot {
                        let (owner, parent) = parents[&g];
                        owners[g] = Some(owner);
                        slot = parent;
                    }
                    continue 'next;
                }
            }
        }
        errors.push(i);
    }
    errors
}

#[cfg(feature = "python")]
type Number<'py> = Option<Bound<'py, PyAny>>;
#[cfg(feature = "python")]
type Pair<'py> = (Number<'py>, Number<'py>);

// Keep Python's original int or float and exponentiation for persisted digests.
#[cfg(feature = "python")]
#[pyfunction]
fn plan_forecast<'py>(
    value: Bound<'py, PyAny>,
    actual: Number<'py>,
    probability: bool,
) -> PyResult<Pair<'py>> {
    let numeric = value.is_exact_instance_of::<PyInt>() || value.is_exact_instance_of::<PyFloat>();
    let max = if probability { 1. } else { f64::MAX };
    if !numeric || !value.ge(0)? || !value.le(max)? {
        return Ok((None, None));
    }
    let error = match actual {
        None => None,
        Some(y) if probability => Some(value.sub(y)?.pow(2, value.py().None())?),
        Some(y) => Some(y.sub(&value)?),
    };
    Ok((Some(value), error))
}

#[cfg_attr(feature = "python", derive(IntoPyObject))]
pub struct Bin {
    pub lower: f64,
    pub upper: f64,
    pub count: usize,
    pub predicted: f64,
    pub observed: f64,
}

// A mixed integer/float series must retain Python's summation order and types.
#[cfg(feature = "python")]
fn mean(values: Vec<Bound<'_, PyAny>>) -> PyResult<f64> {
    let n = values.len();
    let sum = values[0].py().import("builtins")?.getattr("sum")?;
    sum.call1((values,))?.div(n)?.extract()
}

pub type Calibration = (usize, Option<f64>, Option<f64>, Vec<Bin>);
#[cfg(feature = "python")]
#[pyfunction]
fn plan_calibration(rows: Vec<(Bound<'_, PyBool>, Bound<'_, PyAny>)>) -> PyResult<Calibration> {
    let mut samples = Vec::with_capacity(rows.len());
    for (label, value) in rows {
        let win = label.is_true();
        let prediction = match plan_forecast(value, Some(label.into_any()), true)? {
            (Some(value), Some(error)) => Some((value.extract::<f64>()?, value, error)),
            _ => None,
        };
        samples.push((win, prediction));
    }
    feedback::calibration(samples, mean)
}

/// Missing labels only exclude their own pair. Missing costs or times block that whole delta.
#[cfg(feature = "python")]
#[pyfunction]
fn paired_delta(pairs: Vec<Pair<'_>>, complete: bool) -> PyResult<(usize, Option<f64>)> {
    let mut diffs = Vec::new();
    for (a, b) in pairs {
        if let (Some(x), Some(y)) = (a, b) {
            if complete
                || (x.is_exact_instance_of::<PyBool>() && y.is_exact_instance_of::<PyBool>())
            {
                diffs.push(y.sub(x)?);
            }
        } else if complete {
            return Ok((0, None));
        }
    }
    let n = diffs.len();
    if n == 0 {
        return Ok((0, None));
    }
    Ok((n, Some(mean(diffs)?)))
}

// Codex protocol::models::{ResponseItem,ContentItem}. The independent reviewer
// admits only completed text and reasoning, including on a cached response.
#[cfg(feature = "python")]
#[pyfunction]
fn plan_review_text(items: &Bound<'_, PyList>) -> PyResult<Option<Py<PyAny>>> {
    let py = items.py();
    let invalid = || pyo3::exceptions::PyValueError::new_err("invalid review output");
    let parts = PyList::empty(py);
    for item in items {
        let row = item.cast::<PyDict>()?;
        let kind = row.as_any().get_item("type")?;
        let message = kind.eq("message")?;
        if !message && !kind.eq("reasoning")? {
            return Err(invalid());
        }
        if let Some(status) = row.get_item("status")? {
            if !status.is_none() && !status.eq("completed")? {
                return Ok(None);
            }
        }
        if message {
            for part in item.get_item("content")?.cast::<PyList>()? {
                let row = part.cast::<PyDict>()?.as_any();
                if !row.get_item("type")?.eq("output_text")? {
                    return Err(invalid());
                }
                parts.append(row.get_item("text")?.cast::<PyString>()?)?;
            }
        }
    }
    Ok(Some(
        PyString::new(py, "")
            .call_method1("join", (parts,))?
            .unbind(),
    ))
}

#[cfg_attr(feature = "python", derive(FromPyObject))]
#[cfg_attr(feature = "python", pyo3(from_item_all))]
pub struct Obligation {
    pub obligation_id: String,
    pub source_id: String,
    pub source: String,
    pub kind: String,
    pub applicability: String,
}

#[cfg_attr(feature = "python", derive(FromPyObject))]
#[cfg_attr(feature = "python", pyo3(from_item_all))]
pub struct Coverage {
    pub source_id: String,
    pub status: String,
}

pub type Violation = Option<&'static str>;
/// Live inventory must enumerate every original source. On parent readback
/// answer sources are optional and child-only contracts do not enlarge the goal.
#[cfg(feature = "python")]
#[pyfunction]
fn inventory_error(
    items: Vec<Obligation>,
    entries: Vec<Coverage>,
    unknown: bool,
    sources: &Bound<'_, PyDict>,
    required: Option<Vec<String>>,
) -> PyResult<Violation> {
    let frozen = required.is_some();
    let uncertain = unknown
        || items.iter().any(|o| o.applicability == "unknown")
        || entries.iter().any(|e| e.status == "unknown");
    if frozen && uncertain {
        return Ok(Some("selection_inventory_unknown"));
    }
    let ids: HashSet<_> = items.iter().map(|o| &o.obligation_id).collect();
    let rows: HashMap<_, _> = entries
        .iter()
        .map(|r| (r.source_id.as_str(), r.status.as_str()))
        .collect();
    let duplicates = ids.len() != items.len();
    let repeated = rows.len() != entries.len();
    if frozen && (duplicates || repeated) {
        return Ok(Some("selection_inventory_duplicate"));
    }
    if duplicates {
        return Ok(Some("plan_review_obligation_duplicate"));
    }
    let mentioned: HashSet<_> = items.iter().map(|o| o.source_id.as_str()).collect();
    if let Some(required) = required {
        if required.iter().any(|k| !rows.contains_key(k.as_str())) {
            return Ok(Some("selection_inventory_source_missing"));
        }
        if rows.get("request") != Some(&"enumerated") {
            return Ok(Some("selection_inventory_request_omitted"));
        }
        if rows
            .get("host:constraints")
            .is_some_and(|s| *s != "enumerated")
        {
            return Ok(Some("selection_inventory_host_constraints_omitted"));
        }
        for r in &entries {
            if (r.status == "enumerated") != mentioned.contains(r.source_id.as_str()) {
                return Ok(Some("selection_inventory_source_mismatch"));
            }
            if !r.source_id.starts_with("child:") && !sources.contains(&r.source_id)? {
                return Ok(Some("selection_inventory_source_unknown"));
            }
        }
    } else {
        if repeated || rows.len() != sources.len() {
            return Ok(Some("plan_review_source_omitted"));
        }
        for id in rows.keys() {
            if !sources.contains(*id)? {
                return Ok(Some("plan_review_source_omitted"));
            }
        }
    }
    let mut seen = HashSet::new();
    for o in &items {
        let id = o.source_id.as_str();
        let blank = blank(&o.source);
        if frozen {
            if !rows.contains_key(id) || blank {
                return Ok(Some("selection_inventory_source_mismatch"));
            }
            if id.starts_with("child:") {
                continue;
            }
        }
        let mismatch = "selection_obligation_source_mismatch";
        let Some(src) = sources.get_item(id)? else {
            return Ok(Some(if frozen {
                mismatch
            } else {
                "plan_review_source_fabricated"
            }));
        };
        let error = if blank || !src.is_truthy()? || !src.get_item("text")?.contains(&o.source)? {
            "plan_review_source_fabricated"
        } else if !src.get_item("allowed_kinds")?.contains(&o.kind)? {
            "plan_review_source_kind_invalid"
        } else {
            ""
        };
        if !error.is_empty() {
            return Ok(Some(if frozen { mismatch } else { error }));
        }
        if frozen && !seen.insert((id, &o.kind, &o.source)) {
            return Ok(Some("selection_inventory_ambiguous_obligations"));
        }
    }
    if !frozen {
        for r in entries {
            let id = r.source_id.as_str();
            if (r.status == "enumerated") != mentioned.contains(id) {
                return Ok(Some("plan_review_source_coverage_invalid"));
            }
            if (matches!(id, "request" | "host:constraints") || id.starts_with("child:"))
                && r.status != "enumerated"
            {
                return Ok(Some("plan_review_inventory_incomplete"));
            }
        }
        if uncertain || !items.iter().any(|o| o.applicability == "remaining_child") {
            return Ok(Some("plan_review_inventory_unknown"));
        }
    }
    Ok(None)
}

/// Preserve Python code point positions in the frozen span manifest. Unlike
/// budget truncation, review may only partition text, never omit a passage.
#[cfg_attr(feature = "python", derive(IntoPyObject))]
pub struct SourceSpan {
    pub span_id: String,
    pub source_id: String,
    pub start: usize,
    pub end: usize,
    pub text: String,
}

#[cfg(feature = "python")]
#[pyfunction]
fn goal_source_spans(sources: &Bound<'_, PyDict>, limit: usize) -> PyResult<Vec<SourceSpan>> {
    let mut spans = Vec::new();
    for (id, source) in sources {
        let id = id.cast::<PyString>()?.to_str()?;
        if id.starts_with("history:") {
            continue;
        }
        let value = source.get_item("text")?;
        let text = value.cast::<PyString>()?.to_str()?;
        append_source(&mut spans, id, text, limit)
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
    }
    Ok(spans)
}

pub fn append_source(
    spans: &mut Vec<SourceSpan>,
    id: &str,
    text: &str,
    limit: usize,
) -> Result<(), &'static str> {
    let (mut offset, mut start, mut begin) = (0, 0, 0);
    for (byte, ch) in text.char_indices() {
        offset += 1;
        let end = byte + ch.len_utf8();
        if offset - start < 4000
            && end < text.len()
            && !matches!(ch, '\n' | '。' | '！' | '？' | '；' | ';')
        {
            continue;
        }
        let piece = &text[begin..end];
        if !blank(piece) {
            if spans.len() == limit {
                return Err("Original source exceeds bounded review capacity");
            }
            spans.push(SourceSpan {
                span_id: format!("{id}@{start}:{offset}"),
                source_id: id.into(),
                start,
                end: offset,
                text: piece.into(),
            });
        }
        (start, begin) = (offset, end);
    }
    Ok(())
}
/// An incorrect ID is repairable only when its verbatim source already
/// supports the claimed kind. Index both identities once per frozen review.
#[cfg_attr(feature = "python", pyfunction)]
pub fn obligation_mismatches(
    expected: HashMap<String, Goal>,
    actual: Vec<(String, Goal)>,
) -> Vec<String> {
    let by_quote: HashSet<_> = expected.values().map(|(s, _, q)| (s, q)).collect();
    let by_kind: HashSet<_> = expected.values().collect();
    let mut errors = Vec::new();
    for (id, goal) in actual {
        let original = expected.get(&id);
        if !by_kind.contains(&goal)
            && (by_quote.contains(&(&goal.0, &goal.2)) || original.is_some_and(|o| o.1 != goal.1))
        {
            errors.push(format!(
                "goal_obligation_kind_changed: 目标 {id} 改变了原业务交付类型"
            ));
        } else if original.is_none() {
            errors.push(format!(
                "goal_obligation_unknown: 目标 {id} 不属于原冻结清单"
            ));
        } else if original != Some(&goal) {
            errors.push(format!(
                "goal_obligation_changed: 目标 {id} 改变了原义务或交付类型"
            ));
        }
    }
    errors
}

#[cfg_attr(feature = "python", derive(FromPyObject))]
pub struct SpanClaim {
    pub goal_id: String,
    pub source_id: String,
    pub source: String,
    pub source_span_ids: Vec<String>,
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn goal_span_errors(
    expected: BTreeMap<String, (String, String)>,
    goals: Vec<SpanClaim>,
) -> Vec<String> {
    let mut covered = HashSet::new();
    let mut errors = Vec::new();
    for goal in &goals {
        let id = &goal.goal_id;
        match goal.source_span_ids.as_slice() {
            [] if goal.source_id.starts_with("history:") => (),
            [key] => {
                if expected.get(key).is_some_and(|(source, text)| {
                    *source == goal.source_id && text.contains(&goal.source)
                }) {
                    covered.insert(key);
                } else {
                    errors.push(format!("目标 {id} 与原文段或核验批次不一致"));
                }
            }
            _ => errors.push(format!("目标 {id} 缺少唯一原文段绑定")),
        }
    }
    let missing: Vec<_> = expected
        .keys()
        .filter(|k| !covered.contains(k))
        .cloned()
        .collect();
    if !missing.is_empty() {
        errors.push(format!("原始来源段未完整覆盖：{}", missing.join(",")));
    }
    errors
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn review_tally(
    goals: Vec<(String, String, Option<String>, bool)>,
    complete: bool,
) -> (&'static str, usize, bool) {
    let mut mode = "reply";
    let mut verified = 0;
    let mut delivered = complete;
    for (kind, status, basis, plan) in goals {
        if matches!(kind.as_str(), "read" | "write") {
            mode = "business";
        }
        delivered &= status != "unmet";
        let file = matches!(basis.as_deref(), Some("passages" | "complete"));
        if status == "satisfied"
            && (!file || complete)
            && (kind != "planned_action" || (complete && plan))
        {
            verified += 1;
        }
    }
    (mode, verified, delivered)
}

/// Only marker starts matter: a dotted path already starts with a number and a dot.
/// Keep offsets in Python characters, including all continuation lines.
#[cfg(feature = "python")]
#[pyfunction]
fn review_segment_items(
    py: Python<'_>,
    text: &str,
    capacity: i64,
) -> PyResult<Option<(usize, Vec<usize>)>> {
    let size = (capacity.saturating_sub(512) / 384).clamp(1, 16) as usize;
    let mut starts = Vec::new();
    let mut offset = 0;
    for line in text.split_inclusive('\n') {
        let body = line.trim_start_matches([' ', '\t']);
        let marker = if body.starts_with(['-', '*']) {
            body[1..].starts_with([' ', '\t'])
        } else if let Some((number, _)) = body.split_once(['.', ')', '、', ':', '：']) {
            if number.is_ascii() {
                !number.is_empty() && number.bytes().all(|b| b.is_ascii_digit())
            } else {
                // Python's Unicode decimal table determines the historical checkpoint digest.
                PyString::new(py, number)
                    .call_method0("isdecimal")?
                    .is_truthy()?
            }
        } else {
            false
        };
        if marker {
            starts.push(offset);
        }
        offset += line.chars().count();
    }
    if starts.len() <= size {
        return Ok(None);
    }
    starts.push(offset);
    Ok(Some((size, starts)))
}

// Codex ext/goal/src/accounting.rs measures only changes since the preceding
// checkpoint. XCAGI additionally keeps unsettled amounts unknown, even when
// the root later settles, and never treats an interval as strategy reward.
#[cfg(feature = "python")]
mod accounting {
    use super::{revision_failures, Dict};
    use crate::{
        context::View,
        memory_graph::object,
        request::{gateway_terminal, model_unsettled},
    };
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyFloat, PyInt, PyList},
    };
    type Obj<'p> = Bound<'p, PyAny>;

    fn number(row: &Dict<'_>, key: &str) -> PyResult<Option<f64>> {
        let Some(v) = row.get_item(key)? else {
            return Ok(None);
        };
        if !v.is_exact_instance_of::<PyInt>() && !v.is_exact_instance_of::<PyFloat>() {
            return Ok(None);
        }
        let n = v.extract::<f64>()?;
        Ok((n.is_finite() && n >= 0.).then_some(n))
    }

    fn mapping<'p>(v: Obj<'p>) -> PyResult<Dict<'p>> {
        if v.is_truthy()? {
            Ok(v.cast_into()?)
        } else {
            Ok(PyDict::new(v.py()))
        }
    }

    fn settled(meta: &Dict<'_>, runtime: &Dict<'_>) -> PyResult<bool> {
        let requests = dict_field!(runtime, "model_requests");
        let calls = dict_field!(runtime, "calls");
        if requests.is_truthy()? && !requests.is_instance_of::<PyDict>()
            || calls.is_truthy()? && !calls.is_instance_of::<PyDict>()
            || model_unsettled(runtime, false)?
            || (meta.contains("reserved_cost_units")?
                && number(meta, "reserved_cost_units")? != Some(0.))
        {
            return Ok(false);
        }
        if let Ok(requests) = requests.cast::<PyDict>() {
            for (_, request) in requests.iter() {
                let Ok(row) = request.cast::<PyDict>() else {
                    return Ok(false);
                };
                if !gateway_terminal(row)? {
                    return Ok(false);
                }
            }
        }
        if let Ok(calls) = calls.cast::<PyDict>() {
            for (_, call) in calls.iter() {
                let Ok(row) = call.cast::<PyDict>() else {
                    return Ok(false);
                };
                let state = dict_field!(row, "state");
                state.hash()?;
                if !matches!(
                    state.extract::<&str>(),
                    Ok("completed" | "failed" | "cancelled" | "rejected" | "blocked")
                ) || !dict_field!(row, "reservation_state").eq("settled")?
                    || number(row, "reservation_units")? != Some(0.)
                    || number(row, "accounted_cost_units")?.is_none()
                {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }

    #[pyfunction]
    pub(super) fn revision_snapshot<'p>(
        run: &Obj<'p>,
        previous: &Obj<'p>,
        event_time: f64,
        digest: &Obj<'p>,
        verified: &Obj<'p>,
    ) -> PyResult<Dict<'p>> {
        let py = run.py();
        let meta = run.getattr("metadata")?.cast_into::<PyDict>()?;
        let runtime = mapping(dict_field!(&meta, "xiaox_runtime"))?;
        let calls = mapping(dict_field!(&runtime, "calls"))?;
        let plan = mapping(previous.clone())?;
        let nodes = mapping(dict_field!(&plan, "nodes"))?;
        let mut active = number(&runtime, "active_seconds")?;
        if let (Some(t), Some(start)) = (&mut active, number(&runtime, "active_started_at")?) {
            *t += (event_time - start).max(0.);
        }
        let snapshots = PyDict::new(py);
        let keys = calls.keys();
        keys.sort()?;
        let (mut accepted, mut failed, mut unknown, mut waiting) = (0usize, 0usize, 0usize, 0usize);
        for key in keys.iter() {
            let row = calls.as_any().get_item(&key)?.cast_into::<PyDict>()?;
            let receipt = dict_field!(&row, "receipt");
            let valid = verified.call1((&row,))?;
            accepted += usize::from(valid.is_truthy()?);
            snapshots.set_item(key, object!(py;
                fingerprint: dict_field!(&row, "fingerprint"), goal_node_id: dict_field!(&row, "goal_node_id"),
                plan_version: dict_field!(&row, "hierarchy_plan_version"), child_run_id: dict_field!(&row, "child_run_id"),
                status: dict_field!(&row, "status"), state: dict_field!(&row, "state"),
                read_only: dict_field!(&row, "read_only"), reservation_state: dict_field!(&row, "reservation_state"),
                reservation_units: number(&row, "reservation_units")?, accounted_cost_units: number(&row, "accounted_cost_units")?,
                receipt_sha256: digest.call1((&receipt,))?, verified: valid,
            ))?;
            let mut status = if receipt.is_truthy()? {
                dict_field!(receipt.cast::<PyDict>()?, "status")
            } else {
                receipt
            };
            if !status.is_truthy()? {
                status = dict_field!(&row, "status");
            }
            if !status.is_truthy()? {
                status = dict_field!(&row, "state");
            }
            match status.str()?.to_str()? {
                "failed" => failed += 1,
                "unknown" | "outcome_unknown" => unknown += 1,
                "waiting_approval" | "waiting_auth" | "waiting_user" | "blocked" => waiting += 1,
                _ => {}
            }
        }
        let (mut atomic, mut composite) = (0usize, 0usize);
        for (_, node) in nodes.iter() {
            let kind = dict_field!(node.cast::<PyDict>()?, "kind");
            atomic += usize::from(kind.eq("atomic")?);
            composite += usize::from(kind.eq("composite")?);
        }
        let allowed = dict_field!(&runtime, "allowed_actions");
        let depth = match plan.get_item("quality")? {
            Some(q) => q.call_method1("get", ("maximum_depth", 0))?,
            None => 0usize.into_pyobject(py)?.into_any(),
        };
        let counts = object!(py;
            nodes: nodes.len(), atomic: atomic, composite: composite, maximum_depth: depth,
            calls: calls.len(), verified_calls: accepted, failed_calls: failed,
            unknown_calls: unknown, waiting_calls: waiting, model_calls: run.getattr("llm_calls")?.len()?,
            allowed_actions: if allowed.is_truthy()?{allowed.len()?}else{0},
        );
        Ok(object!(py;
            plan_digest: digest.call1((previous,))?, plan_version: plan.call_method1("get",("version", 0))?,
            calls: snapshots, calls_sha256: digest.call1((calls,))?, counts: counts,
            budget_units: number(&meta, "ai_cost_budget_units")?, spent_units: number(&meta, "ai_cost_units_total")?,
            accounting_settled: settled(&meta, &runtime)?, reserved_units: number(&meta, "reserved_cost_units")?,
            active_seconds: active, deadline_at: number(&runtime, "deadline_at")?,
        ))
    }

    fn delta(before: Option<f64>, after: Option<f64>) -> Option<f64> {
        before
            .zip(after)
            .and_then(|(a, b)| (b >= a).then_some(b - a))
    }

    #[pyfunction]
    pub(super) fn revision_accounting<'p>(
        run: &Obj<'p>,
        rows: &Bound<'p, PyList>,
        digest: &Obj<'p>,
    ) -> PyResult<Dict<'p>> {
        let py = run.py();
        let meta = run.getattr("metadata")?.cast_into::<PyDict>()?;
        let runtime = mapping(dict_field!(&meta, "xiaox_runtime"))?;
        let paid = settled(&meta, &runtime)?;
        let total = if paid {
            number(&meta, "ai_cost_units_total")?
        } else {
            None
        };
        let active = if dict_field!(&runtime, "active_started_at").is_none() {
            number(&runtime, "active_seconds")?
        } else {
            None
        };
        let mut times = Vec::with_capacity(rows.len() + 1);
        let mut sequences = Vec::with_capacity(rows.len());
        for row in rows.iter() {
            sequences.push(row.get_item("event_sequence")?.extract::<usize>()?);
            let state = match row.cast::<PyDict>()?.get_item("before_state")? {
                Some(state) => state.cast_into::<PyDict>()?,
                None if times.is_empty() => PyDict::new(py),
                None => {
                    return Err(pyo3::exceptions::PyAttributeError::new_err(
                        "'NoneType' object has no attribute 'get'",
                    ))
                }
            };
            times.push((
                dict_field!(&state, "accounting_settled").is_true(),
                number(&state, "spent_units")?,
                number(&state, "active_seconds")?,
            ));
        }
        let (initial_settled, initial_cost, initial_time) =
            times.first().copied().unwrap_or_default();
        times.push((paid, total, active));
        let intervals = PyDict::new(py);
        if !rows.is_empty() {
            let failures = revision_failures(run.getattr("events")?.cast()?, sequences)?;
            for (i, events) in failures.into_iter().enumerate() {
                let row = rows.get_item(i)?;
                let end = if i + 1 < rows.len() {
                    Some(rows.get_item(i + 1)?.get_item("event_id")?)
                } else {
                    None
                };
                let evidence = PyList::empty(py);
                for event in events {
                    evidence.append(object!(py;
                        event_ref: digest.call1((event.getattr("event_id")?,))?,
                        event_type: event.getattr("event_type")?,
                        error_code: dict_field!(event.getattr("data")?.cast_into::<PyDict>()?, "error_code"),
                        evidence_level: "HOST_OBSERVATION",
                    ))?;
                }
                let ((a, start, time), (b, stop, until)) = (times[i], times[i + 1]);
                intervals.set_item(row.get_item("decision_id")?, object!(py;
                    cost_units: if a && b { delta(start, stop) } else { None }, accounting_settled: a && b,
                    cost_basis: "settled_accounting_increment_not_causal_strategy_cost",
                    active_seconds: delta(time, until), scope: "disjoint_revision_interval",
                    from_event_id: row.get_item("event_id")?, to_event_id: end, cause_evidence: evidence,
                    causal_effect: py.None(), credit_assignment: "independent_local_attribution_required",
                ))?;
            }
        }
        Ok(object!(py;
            protocol: "xcmax.replanning-accounting.v1", root_total_cost_units: total, root_active_seconds: active,
            before_first_revision_cost_units: if initial_settled { initial_cost } else { None },
            before_first_revision_active_seconds: initial_time,
            revision_count: rows.len(), root_status: run.getattr("status")?, decisions: intervals, reward: py.None(),
        ))
    }
}

/// Preserve the frozen critic's dimension order, including unknown accounting.
#[cfg(feature = "python")]
#[pyfunction]
fn revision_features(state: &Bound<'_, PyAny>, limits: (f64, f64, f64)) -> PyResult<Vec<f64>> {
    let (versions, nodes, depth) = limits;
    let counts = state.get_item("counts")?;
    let count = |key: &str| counts.get_item(key)?.extract::<Option<f64>>();
    let value = |key: &str| state.get_item(key)?.extract::<Option<f64>>();
    let ratio = |x: Option<f64>, limit: f64| match (x, limit) {
        (None, _) | (_, 0.) => 0.,
        (Some(n), d) => (n / d).min(1.),
    };
    let calls = counts.get_item("calls")?.extract::<f64>()?;
    let budget = value("budget_units")?.unwrap_or(0.);
    let mut result = vec![ratio(value("plan_version")?, versions)];
    for key in ["nodes", "composite", "atomic"] {
        result.push(ratio(count(key)?, nodes));
    }
    result.push(ratio(count("maximum_depth")?, depth));
    result.push(ratio(Some(calls), 1024.));
    for key in [
        "verified_calls",
        "failed_calls",
        "unknown_calls",
        "waiting_calls",
    ] {
        result.push(ratio(count(key)?, calls.max(1.)));
    }
    result.extend([
        f64::from(budget > 0.),
        ratio(value("spent_units")?, budget),
        ratio(value("reserved_units")?, budget),
        ratio(count("allowed_actions")?, 256.),
        ratio(count("model_calls")?, 1024.),
        ratio(value("active_seconds")?, 3570.),
    ]);
    Ok(result)
}

/// Index failure ordinals once. A revision owns neither boundary event.
#[cfg(feature = "python")]
#[pyfunction]
fn revision_failures<'py>(
    events: &Bound<'py, PyList>,
    sequences: Vec<usize>,
) -> PyResult<Vec<Vec<Bound<'py, PyAny>>>> {
    let kind = pyo3::intern!(events.py(), "event_type");
    let mut failures = vec![];
    for (i, event) in events.iter().enumerate() {
        let tag = event.getattr(kind)?;
        if matches!(
            tag.extract::<&str>(),
            Ok("tool.failed"
                | "run.failed"
                | "tool.permission_denied"
                | "runtime.goal.verification.failed")
        ) {
            failures.push(i + 1);
        }
    }
    let mut result = Vec::with_capacity(sequences.len());
    for (i, start) in sequences.iter().enumerate() {
        let end = sequences.get(i + 1).copied().unwrap_or(events.len() + 1);
        let first = failures.partition_point(|p| p <= start);
        let stop = failures.partition_point(|p| *p < end).max(first);
        result.push(
            failures[first..stop]
                .iter()
                .map(|p| events.get_item(p - 1))
                .collect::<PyResult<_>>()?,
        );
    }
    Ok(result)
}

pub fn reviewed_response<V: crate::context::Meter>(
    job: &V,
    row: &V,
    version: &V,
    digest: impl FnOnce(&V) -> Result<V, V::Error>,
) -> Result<Option<V>, V::Error> {
    use crate::goal_admission::{review_output, settled_review};
    if !settled_review(job, row, version)?
        || !row.field("model_identity_verified")?.is_true()
        || row.field("cost_units")?.count(0)?.is_none()
        || !row.field("usage")?.is_object()
    {
        return Ok(None);
    }
    match review_output(row, digest)? {
        Some(raw) if raw.field("status")?.string() == Some("completed") => Ok(Some(raw)),
        _ => Ok(None),
    }
}

#[cfg(feature = "python")]
#[pyfunction]
fn revision_response<'py>(
    job: &Dict<'py>,
    row: &Dict<'py>,
    version: &Bound<'py, PyAny>,
    digest: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    reviewed_response(job.as_any(), row.as_any(), version, |v| digest.call1((v,)))
}

// Legacy reviews use goal IDs in reviewer order. Delivery reviews bind each
// frozen source to exactly one original read/write judgment in contract order.
#[cfg(feature = "python")]
#[pyfunction]
fn revision_judgments<'py>(
    contract: &Bound<'py, PyDict>,
    review: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let ids = contract.as_any().get_item("goal_ids")?;
    let goals = review.get_item("goals")?;
    let Some(sources) = contract.get_item("declared_source_spans")? else {
        let mut selected = vec![];
        for row in goals.try_iter()? {
            let row = row?;
            if ids.contains(row.get_item("goal_id")?)? {
                selected.push(row);
            }
        }
        return Ok(selected);
    };
    const ERROR: &str =
        "independent business judgment does not match the predeclared original source";
    let invalid = || pyo3::exceptions::PyValueError::new_err(ERROR);
    let mut spans = HashMap::new();
    for row in goals.try_iter()? {
        let row = row?;
        let claims = row.get_item("source_span_ids")?;
        let single = claims.cast::<PyList>().is_ok_and(|v| v.len() == 1);
        for id in claims.try_iter()? {
            spans
                .entry(id?.extract::<String>()?)
                .and_modify(|slot| *slot = None)
                .or_insert_with(|| single.then(|| row.clone()));
        }
    }
    let mut selected = vec![];
    for key in ids.try_iter()? {
        let source = sources.get_item(key?)?;
        let id = source.get_item("span_id")?;
        let Some(Some(row)) = spans.get(id.extract::<&str>()?) else {
            return Err(invalid());
        };
        let kind = row.get_item("kind")?;
        let changed = |key: &str| row.get_item(key)?.ne(source.get_item(key)?);
        if changed("source_id")?
            || changed("source")?
            || !matches!(kind.extract::<&str>(), Ok("read" | "write"))
        {
            return Err(invalid());
        }
        selected.push(row.clone())
    }
    Ok(selected)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    feedback::python::register(m)?;
    native_functions!(m;
        selection_projection, revision_features, revision_failures, revision_response,
        revision_judgments, goal_source_spans,
    )?;

    native_functions!(m;
        obligation_mismatches, goal_span_errors, review_tally, review_segment_items,
        plan_review_text, inventory_error, plan_calibration, plan_forecast, paired_delta,
        signals, selection_schedule, select_plans, candidate_score,
    )?;
    m.add("PLAN_WEIGHTS", WEIGHTS.into_py_dict(m.py())?)?;
    native_functions!(m; stress_plan, uncovered_goals, accounting::revision_accounting, accounting::revision_snapshot)
}

#[test]
fn no_unproved_or_overlapping_plan() {
    let policy = Policy {
        deadline_ms: 5,
        minimum_confidence: 0.5,
        ..Policy::default()
    };
    let missing = score(WEIGHTS.map(|(_, w)| (None, 0., w)), true);
    assert_eq!(missing.point, None);
    assert_eq!((missing.lower, missing.upper), (0., 1.));
    let node = |id: &str| Node {
        node_id: id.into(),
        duration_ms: 2,
        resources: HashMap::from([("a".into(), 1)]),
        ..Node::default()
    };
    let row = Row {
        candidate_id: "x".into(),
        constraint_status: "FEASIBLE".into(),
        schedule_nodes: vec![node("a"), node("b")],
        resource_capacities: HashMap::from([("a".into(), 1)]),
        ..Row::default()
    };
    let score = score(WEIGHTS.map(|(_, w)| (Some(1.), 1., w)), true);
    let ranking = rank(vec![(row, score)], None, policy);
    assert!(matches!(
        ranking.choose("enumeration"),
        Choice::Rejected("UNKNOWN", _)
    ));
    let Choice::Solve(objective) = ranking.choose("auto") else {
        panic!()
    };
    let proof = |start, actual| {
        let schedule = HashMap::from([("a".into(), [0, 2]), ("b".into(), [start, start + 2])]);
        ranking
            .proof_error::<()>("x", "OPTIMAL", || Ok(schedule), || Ok(actual))
            .unwrap()
    };
    let value = objective["x"] as f64;
    assert_eq!(proof(1, value), Some("solver_schedule_mismatch"));
    assert_eq!(proof(2, value + 1.), Some("solver_objective_mismatch"));
    assert_eq!(proof(2, value), None);
}
