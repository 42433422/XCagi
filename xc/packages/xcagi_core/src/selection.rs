//! XCAGI's bounded host decision. Scoring never authorizes an execution.
use crate::{plan::PlanGraph, time_budget::duration};
use pyo3::{
    prelude::*,
    types::{IntoPyDict, PyBool, PyBoolMethods, PyDict, PyFloat, PyInt, PyList, PyString},
};
use std::collections::{BTreeMap, HashMap, HashSet};

type Score = (f64, f64, f64, Vec<f64>);
type Dict<'py> = Bound<'py, PyDict>;

const WEIGHTS: [(&str, f64); 9] = [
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

#[pyfunction]
fn candidate_score<'py>(signals: Dict<'py>, weights: Dict<'py>) -> PyResult<Dict<'py>> {
    let result = PyDict::new(signals.py());
    project_score(signals, &weights, &result)?;
    Ok(result)
}

// Decimal midpoint products can round onto a tie. Only these require the
// decimal formatter to recover which side of the boundary the input was on.
fn rounded(x: f64) -> PyResult<f64> {
    let scaled = x * 1e9;
    if scaled.fract().abs() == 0.5 {
        return Ok(format!("{x:.9}").parse()?);
    }
    Ok(scaled.round() / 1e9)
}

/// Canonical order for bounds, original signal order for observations.
fn project_score(signals: Dict<'_>, weights: &Dict<'_>, out: &Dict<'_>) -> PyResult<Score> {
    let py = signals.py();
    let mut low = [[0.; 2]; 9];
    let mut high = low;
    let mut point = low;
    let mut confidence = low;
    let mut count = 0;
    let mut vector = vec![0.; 9];
    let mut unknown = Vec::new();
    let sources = PyDict::new(py);
    let lower_dimensions = PyDict::new(py);
    let mut values: [Option<_>; 9] = Default::default();
    for (key, s) in signals.iter() {
        let name = key.extract::<String>()?;
        let i = WEIGHTS
            .iter()
            .position(|(k, _)| *k == name)
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err(name))?;
        let value = s
            .getattr(pyo3::intern!(py, "value"))?
            .extract::<Option<f64>>()?;
        let c = s
            .getattr(pyo3::intern!(py, "confidence"))?
            .extract::<f64>()?;
        let w = weights.as_any().get_item(&key)?.extract::<f64>()?;
        if let Some(v) = value {
            point[count][1] = w * v;
            confidence[count][1] = w * c;
            count += 1;
        }
        values[i] = Some((value, c, w, s.getattr(pyo3::intern!(py, "source"))?));
    }
    for (i, (key, _)) in WEIGHTS.iter().enumerate() {
        let (v, c, w) = if let Some((v, c, w, source)) = values[i].take() {
            sources.set_item(key, source)?;
            (v, c, w)
        } else {
            sources.set_item(key, "unknown")?;
            (None, 0., weights.as_any().get_item(key)?.extract()?)
        };
        if v.is_none() {
            unknown.push(key);
        }
        let error = 1. - c;
        let lower = (v.unwrap_or(0.) - error).max(0.);
        low[i][1] = w * lower;
        high[i][1] = w * (v.unwrap_or(1.) + error).min(1.);
        vector[i] = rounded(lower)?;
        lower_dimensions.set_item(key, vector[i])?;
    }
    let accurate = py.version_info().minor >= 12;
    let sum = |values: &[[f64; 2]]| rounded(duration(values, accurate));
    let (lower, upper, confidence) = (sum(&low)?, sum(&high)?, sum(&confidence[..count])?);
    let known = unknown.is_empty().then(|| sum(&point)).transpose()?;
    unknown.sort_unstable();
    out.set_item(
        "uncertainty_method",
        "policy_band_not_statistical_confidence_interval",
    )?;
    out.set_item("lower", lower)?;
    out.set_item("upper", upper)?;
    out.set_item("point", known)?;
    out.set_item("confidence", confidence)?;
    out.set_item("unknown_dimensions", unknown)?;
    out.set_item("lower_dimensions", lower_dimensions)?;
    out.set_item("evidence_sources", sources)?;
    Ok((lower, upper, confidence, vector))
}

#[derive(FromPyObject)]
struct Node {
    duration_ms: i64,
    release_ms: i64,
    node_id: String,
    depends_on: Vec<String>,
    resources: HashMap<String, u32>,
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

#[derive(FromPyObject)]
struct Row {
    candidate_id: String,
    fingerprint: String,
    constraint_status: String,
    rejection_reasons: Vec<String>,
    cost_units: u64,
    duration_ms: u64,
    schedule_nodes: Vec<Node>,
    resource_capacities: HashMap<String, u32>,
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

type Solution<'p> = (String, Option<String>, Dict<'p>, String, Dict<'p>);
const UNCERTAIN: [&str; 3] = [
    "hard_constraints_unknown",
    "insufficient_confidence",
    "resource capacity is unknown",
];
// Only the host's CP-SAT adapter constructs an OR-Tools model. Both paths
// enforce the same current-plan switch margin after checking feasibility.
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
    if ids.len() != evaluations.len()
        || !ids.iter().all(|k| original.contains_key(k))
        || current.as_ref().is_some_and(|k| !ids.contains(k))
    {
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
    // Preserve input order in the report, canonical ID order for ties.
    ranked.sort_unstable_by(|a, b| a.0.candidate_id.cmp(&b.0.candidate_id));
    let budget = policy.getattr("budget_units")?.extract::<u64>()?;
    let deadline = policy.getattr("deadline_ms")?.extract::<u64>()?;
    let minimum = policy.getattr("minimum_confidence")?.extract::<f64>()?;
    let cost = policy.getattr("switch_cost")?.extract::<f64>()?;
    let margin = policy.getattr("switch_margin")?.extract::<f64>()?;
    let mut seen = HashMap::new();
    let mut rejected = BTreeMap::new();
    let mut unknown = false;
    let mut valid = BTreeMap::new();
    for (mut row, (lower, upper, confidence, vector)) in ranked {
        let id = &row.candidate_id;
        let mut reasons = std::mem::take(&mut row.rejection_reasons);
        let status = row.constraint_status.as_str();
        if status != "FEASIBLE" {
            reasons.push(format!("hard_constraints_{}", status.to_lowercase()));
        }
        if row.cost_units > budget {
            reasons.push("budget_exceeded".into());
        }
        if row.schedule_nodes.is_empty() && row.duration_ms > deadline {
            reasons.push("deadline_exceeded".into());
        }
        if confidence < minimum {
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
            valid.insert(id.clone(), (row, lower, upper, vector));
        } else {
            unknown |=
                status != "INFEASIBLE" && reasons.iter().any(|s| UNCERTAIN.contains(&s.as_str()));
            rejected.insert(row.candidate_id, reasons);
        }
    }
    let mut front = Vec::new();
    let mut blocked = Vec::new();
    let active = current.as_ref().and_then(|id| valid.get(id));
    let mut best = None;
    let mut max = f64::NEG_INFINITY;
    for (id, (_, lower, _, v)) in &valid {
        let dominates = |other: &Vec<f64>| other != v && other.iter().zip(v).all(|(a, b)| a >= b);
        if !valid.values().any(|(_, _, _, w)| dominates(w)) {
            front.push(id.clone());
        }
        if current.as_ref() != Some(id)
            && active.is_some_and(|(_, _, u, _)| *lower <= u + cost + margin)
        {
            blocked.push(id.clone());
        }
        if *lower > max {
            max = *lower;
            best = Some(id.clone());
        }
    }
    report.set_item("scores", &scores)?;
    report.set_item("rejected", rejected)?;
    report.set_item("pareto_candidate_ids", front)?;
    if valid.is_empty() {
        return finish(
            if unknown { "UNKNOWN" } else { "INFEASIBLE" },
            "no_eligible_candidate",
        );
    }
    let complex = valid
        .values()
        .any(|(row, ..)| !row.schedule_nodes.is_empty());
    let solver: String = policy.getattr("solver")?.extract()?;
    if complex && solver == "enumeration" {
        return finish("UNKNOWN", "constraint_solver_required");
    }
    let selected = if complex || solver == "cp_sat" {
        // Dominated candidates can still be the only schedulable plans.
        let rows = PyList::new(py, valid.keys().map(|k| original[k]))?;
        let mut objective = HashMap::new();
        for (i, (k, (_, lower, _, _))) in valid.iter().enumerate() {
            let value = (lower * 1e6).round_ties_even() as i64;
            objective.insert(k, value * (valid.len() as i64 + 1) - i as i64);
        }
        let (status, selected, schedule, reason, proof): Solution =
            solve.call1((rows, &objective, &policy))?.extract()?;
        report.set_item("solver", "ortools_cp_sat")?;
        report.set_item("objective_precision", 1e-6)?;
        report.set_item("solver_proof", &proof)?;
        if let Some(id) = &selected {
            let Some((row, ..)) = valid.get(id) else {
                return finish("MODEL_INVALID", "solver_selection_mismatch");
            };
            if !matches!(status.as_str(), "OPTIMAL" | "FEASIBLE") {
                return finish("MODEL_INVALID", "solver_selection_mismatch");
            }
            if !schedule_valid(row, schedule.extract()?, deadline as i64) {
                return finish("MODEL_INVALID", "solver_schedule_mismatch");
            }
            let actual = proof
                .as_any()
                .get_item("objective_value")?
                .extract::<f64>()?;
            if !actual.is_finite() || (actual - objective[id] as f64).abs() > 0.01 {
                return finish("MODEL_INVALID", "solver_objective_mismatch");
            }
        }
        report.set_item("schedule", schedule)?;
        finish(&status, &reason)?;
        selected
    } else {
        finish("OPTIMAL", "finite_candidate_enumeration")?;
        best
    };
    if selected.as_ref().is_some_and(|k| blocked.contains(k)) {
        report.set_item("schedule", PyDict::new(py))?;
        report.set_item("continue_candidate_id", current)?;
        return finish("UNKNOWN", "switch_gain_not_established");
    }
    report.set_item("selected_candidate_id", selected)
}

type Signal = (&'static str, f64, &'static str, f64);
type Estimate = Option<(f64, f64)>;

// Inputs come only from the independent review and the original authorised specs.
// A single non-repeatable write limits recovery, regardless of any extra reads.
#[pyfunction]
fn selection_signals(
    verdict: (bool, Vec<String>, Option<f64>, f64),
    review: (bool, f64),
    tools: Vec<(String, bool)>,
    limits: [(usize, usize); 3],
    estimates: [Estimate; 2],
    history: (usize, usize),
) -> PyResult<(&'static str, Vec<Signal>)> {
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
            _ => return Err(pyo3::exceptions::PyKeyError::new_err(level.clone())),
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

type Stress = (u64, u64, Vec<u64>, [Option<f64>; 2]);
#[pyfunction]
fn stress_plan(factors: (f64, f64), data: Stress) -> Stress {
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

type Goal = (String, String, String);
/// Augment a distinct satisfied goal per obligation, without recursion on review length.
#[pyfunction]
fn uncovered_goals(items: Vec<Goal>, goals: Vec<Goal>) -> Vec<usize> {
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

type Number<'py> = Option<Bound<'py, PyAny>>;
type Pair<'py> = (Number<'py>, Number<'py>);

// Keep Python's original int or float and exponentiation for persisted digests.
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

#[derive(IntoPyObject)]
struct Bin {
    lower: f64,
    upper: f64,
    count: usize,
    predicted: f64,
    observed: f64,
}

// A mixed integer/float series must retain Python's summation order and types.
fn mean(values: Vec<Bound<'_, PyAny>>) -> PyResult<f64> {
    let n = values.len();
    let sum = values[0].py().import("builtins")?.getattr("sum")?;
    sum.call1((values,))?.div(n)?.extract()
}

type Calibration = (usize, Option<f64>, Option<f64>, Vec<Bin>);
#[pyfunction]
fn plan_calibration(rows: Vec<(Bound<'_, PyBool>, Bound<'_, PyAny>)>) -> PyResult<Calibration> {
    let mut bins = BTreeMap::<usize, (Vec<_>, usize)>::new();
    let mut errors = Vec::new();
    let mut wins = 0;
    let n = rows.len();
    for (label, value) in rows {
        let win = usize::from(label.is_true());
        wins += win;
        let (Some(value), Some(error)) = plan_forecast(value, Some(label.into_any()), true)? else {
            continue;
        };
        let p = value.extract::<f64>()?;
        let (values, hits) = bins.entry(((p * 10.) as usize).min(9)).or_default();
        values.push(value);
        *hits += win;
        errors.push(error);
    }
    let rate = (n > 0).then(|| wins as f64 / n as f64);
    let predicted = errors.len();
    let brier = (predicted > 0).then(|| mean(errors)).transpose()?;
    let mut report = Vec::new();
    for (i, (values, hits)) in bins {
        let count = values.len();
        report.push(Bin {
            lower: i as f64 / 10.,
            upper: (i + 1) as f64 / 10.,
            count,
            predicted: mean(values)?,
            observed: hits as f64 / count as f64,
        });
    }
    Ok((predicted, rate, brier, report))
}

/// Missing labels only exclude their own pair. Missing costs or times block that whole delta.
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

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
struct Obligation {
    obligation_id: String,
    source_id: String,
    source: String,
    kind: String,
    applicability: String,
}

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
struct Coverage {
    source_id: String,
    status: String,
}

type Violation = Option<&'static str>;
/// Live inventory must enumerate every original source. On parent readback
/// answer sources are optional and child-only contracts do not enlarge the goal.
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
#[derive(IntoPyObject)]
struct SourceSpan {
    span_id: String,
    source_id: String,
    start: usize,
    end: usize,
    text: String,
}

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
                    return Err(pyo3::exceptions::PyValueError::new_err(
                        "Original source exceeds bounded review capacity",
                    ));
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
    }
    Ok(spans)
}

fn blank(text: &str) -> bool {
    text.chars()
        .all(|c| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
}

/// An incorrect ID is repairable only when its verbatim source already
/// supports the claimed kind. Index both identities once per frozen review.
#[pyfunction]
fn obligation_mismatches(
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

#[derive(FromPyObject)]
struct SpanClaim {
    goal_id: String,
    source_id: String,
    source: String,
    source_span_ids: Vec<String>,
}

#[pyfunction]
fn goal_span_errors(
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

#[pyfunction]
fn review_tally(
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

/// Preserve the frozen critic's dimension order, including unknown accounting.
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

#[pyfunction]
fn revision_response<'py>(
    job: &Bound<'py, PyDict>,
    row: &Bound<'py, PyDict>,
    version: &Bound<'py, PyAny>,
    digest: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    use crate::goal_admission::{review_response, settled_review_call};
    use crate::verification::{child, flag, text};
    let cost = dict_field!(row, "cost_units");
    if !settled_review_call(job, row, version)?
        || !flag(row, "model_identity_verified", true)?
        || !cost.is_exact_instance_of::<PyInt>()
        || cost.lt(0)?
        || child(row, "usage")?.is_none()
    {
        return Ok(None);
    }
    match review_response(row, digest)? {
        Some(raw) if text(&raw, "status", "completed")? => Ok(Some(raw)),
        _ => Ok(None),
    }
}

// Legacy reviews use goal IDs in reviewer order. Delivery reviews bind each
// frozen source to exactly one original read/write judgment in contract order.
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

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(revision_features, m)?)?;
    m.add_function(wrap_pyfunction!(revision_failures, m)?)?;
    m.add_function(wrap_pyfunction!(revision_response, m)?)?;
    m.add_function(wrap_pyfunction!(revision_judgments, m)?)?;
    m.add_function(wrap_pyfunction!(goal_source_spans, m)?)?;

    m.add_function(wrap_pyfunction!(obligation_mismatches, m)?)?;
    m.add_function(wrap_pyfunction!(goal_span_errors, m)?)?;
    m.add_function(wrap_pyfunction!(review_tally, m)?)?;
    m.add_function(wrap_pyfunction!(review_segment_items, m)?)?;
    m.add_function(wrap_pyfunction!(plan_review_text, m)?)?;
    m.add_function(wrap_pyfunction!(inventory_error, m)?)?;
    m.add_function(wrap_pyfunction!(plan_calibration, m)?)?;
    m.add_function(wrap_pyfunction!(plan_forecast, m)?)?;
    m.add_function(wrap_pyfunction!(paired_delta, m)?)?;
    m.add_function(wrap_pyfunction!(selection_signals, m)?)?;
    m.add_function(wrap_pyfunction!(select_plans, m)?)?;
    m.add_function(wrap_pyfunction!(candidate_score, m)?)?;
    m.add("PLAN_WEIGHTS", WEIGHTS.into_py_dict(m.py())?)?;
    m.add_function(wrap_pyfunction!(stress_plan, m)?)?;
    m.add_function(wrap_pyfunction!(uncovered_goals, m)?)
}
