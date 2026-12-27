//! XCAGI's bounded host decision. Scoring never authorizes an execution.
use crate::{plan::PlanGraph, time_budget::duration};
use pyo3::{
    prelude::*,
    types::{PyBool, PyBoolMethods, PyDict, PyFloat, PyInt, PyList, PyString},
};
use std::collections::{BTreeMap, HashMap, HashSet};

type Metric = (f64, Option<f64>, f64);
type Score = (f64, f64, Option<f64>, f64, Vec<f64>);

/// Canonical dimension order for bounds, original signal order for observations.
/// Match Python sum and 9-place round without double rounding at half steps.
#[pyfunction]
fn score_plan(py: Python<'_>, metrics: Vec<Metric>, order: Vec<usize>) -> PyResult<Score> {
    let round = |x: f64| format!("{x:.9}").parse::<f64>();
    let mut low = Vec::new();
    let mut high = Vec::new();
    let mut vector = Vec::new();
    for &(weight, value, confidence) in &metrics {
        let error = 1. - confidence;
        let lower = (value.unwrap_or(0.) - error).max(0.);
        vector.push(round(lower)?);
        low.push([0., weight * lower]);
        high.push([0., weight * (value.unwrap_or(1.) + error).min(1.)]);
    }
    let sum = |v: &[[f64; 2]]| round(duration(v, py.version_info().minor >= 12));
    let mut point = Vec::new();
    let mut confidence = Vec::new();
    for i in order {
        let &(w, value, c) = metrics
            .get(i)
            .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("unknown dimension"))?;
        if let Some(v) = value {
            point.push([0., w * v]);
            confidence.push([0., w * c]);
        }
    }
    let known = (point.len() == metrics.len())
        .then(|| sum(&point))
        .transpose()?;
    Ok((sum(&low)?, sum(&high)?, known, sum(&confidence)?, vector))
}

#[derive(FromPyObject)]
struct Node {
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

type Rejected = BTreeMap<String, Vec<String>>;
type Ids = Vec<String>;
type Ranking = (Ids, Rejected, bool, Ids, Option<String>, Ids);
const UNCERTAIN: [&str; 3] = [
    "hard_constraints_unknown",
    "insufficient_confidence",
    "resource capacity is unknown",
];
#[pyfunction]
fn rank_plans(
    rows: Vec<(Row, Score)>,
    limits: (u64, u64, f64),
    switching: (Option<String>, f64, f64),
) -> Ranking {
    let (budget, deadline, minimum) = limits;
    let (current, cost, margin) = switching;
    let mut seen = HashMap::new();
    let mut rejected = BTreeMap::new();
    let mut unknown = false;
    let mut eligible = BTreeMap::new();
    for (row, (lower, upper, _, confidence, vector)) in rows {
        let id = row.candidate_id;
        let mut reasons = row.rejection_reasons;
        let status = row.constraint_status;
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
            seen.insert(row.fingerprint, id.clone());
            eligible.insert(id, (lower, upper, vector));
        } else {
            unknown |=
                status != "INFEASIBLE" && reasons.iter().any(|s| UNCERTAIN.contains(&s.as_str()));
            rejected.insert(id, reasons);
        }
    }
    let mut front = Vec::new();
    let mut blocked = Vec::new();
    let active = current.as_ref().and_then(|id| eligible.get(id));
    let mut best = None;
    let mut max = f64::NEG_INFINITY;
    for (id, (lower, _, v)) in &eligible {
        let dominates = |other: &Vec<f64>| other != v && other.iter().zip(v).all(|(a, b)| a >= b);
        if !eligible.values().any(|(_, _, w)| dominates(w)) {
            front.push(id.clone());
        }
        if current.as_ref() != Some(id)
            && active.is_some_and(|(_, u, _)| *lower <= u + cost + margin)
        {
            blocked.push(id.clone());
        }
        if *lower > max {
            max = *lower;
            best = Some(id.clone());
        }
    }
    let ids = eligible.into_keys().collect();
    (ids, rejected, unknown, front, best, blocked)
}

// Preserve input order in the evidence report, canonical ID order when breaking ties.
// Scores never round-trip through Python between evaluation and ranking.
type ScoredPlans = (Vec<Score>, Ranking);
#[pyfunction]
fn score_plans(
    py: Python<'_>,
    rows: Vec<(Row, Vec<Metric>, Vec<usize>)>,
    limits: (u64, u64, f64),
    switching: (Option<String>, f64, f64),
) -> PyResult<ScoredPlans> {
    let mut scores = Vec::with_capacity(rows.len());
    let mut ranked = Vec::with_capacity(rows.len());
    for (row, metrics, order) in rows {
        let score = score_plan(py, metrics, order)?;
        scores.push(score.clone());
        ranked.push((row, score));
    }
    ranked.sort_unstable_by(|a, b| a.0.candidate_id.cmp(&b.0.candidate_id));
    Ok((scores, rank_plans(ranked, limits, switching)))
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
    m.add_function(wrap_pyfunction!(score_plans, m)?)?;
    m.add_function(wrap_pyfunction!(score_plan, m)?)?;
    m.add_function(wrap_pyfunction!(rank_plans, m)?)?;
    m.add_function(wrap_pyfunction!(stress_plan, m)?)?;
    m.add_function(wrap_pyfunction!(uncovered_goals, m)?)
}
