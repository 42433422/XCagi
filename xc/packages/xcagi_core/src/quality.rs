//! A Codex PlanUpdate is an observation, never independent business evidence.
use pyo3::prelude::*;
use std::collections::{BTreeSet, HashMap, HashSet};
type Text = &'static str;
type Dimension = (String, u8, Option<u8>, Text, Text, Text, Text);
type Grade = (Text, Option<f64>, f64, Vec<Dimension>, [Text; 4], Text);

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
struct Evidence {
    rules: bool,
    history: bool,
    tampered: bool,
    complete: bool,
    incomplete: bool,
    inventory: bool,
    observed: bool,
    denied: bool,
    succeeded: bool,
    duplicate: bool,
    omitted: bool,
    graph_error: bool,
    checked: bool,
    inputs_error: bool,
    verified: bool,
}

#[pyfunction]
fn decomposition_grade(weights: Vec<(String, u8)>, e: Evidence) -> Grade {
    let result = |fail, pass| match (fail, pass) {
        (true, _) => "FAIL",
        (_, true) => "PASS",
        _ => "BLOCKED",
    };
    let coverage = result(false, e.inventory && e.complete);
    let observed = e.complete && e.observed;
    let vetoes = [
        result(e.denied, observed),
        result(e.succeeded && e.incomplete, coverage == "PASS"),
        result(false, !e.duplicate && observed),
        result(e.incomplete && e.omitted, coverage == "PASS"),
    ];
    let mut failed = e.tampered || !e.history || vetoes.contains(&"FAIL");
    let mut complete = e.rules && e.history && vetoes.iter().all(|s| *s == "PASS");
    let (mut score, mut confirmed) = (0., 0.);
    let mut rows = Vec::with_capacity(weights.len());
    let review = (result(e.incomplete, true), "INFERENCE", "goal");
    let rejection = ("FAIL", "FACT", "plan");
    let unknown = ("BLOCKED", "UNKNOWN", "");
    for (key, max) in weights {
        let ((mut status, mut level, source), basis) = match key.as_str() {
            "goal_coverage" if e.complete || e.incomplete => (
                review,
                "frozen_obligation_ids_and_independent_result_review",
            ),
            "business_correctness" if e.complete || e.incomplete => {
                (review, "independent_receipts_and_semantic_result_review")
            }
            "dependencies" if e.graph_error => (rejection, "invalid_declared_execution_graph"),
            "dependencies" if e.checked => (
                ("BLOCKED", "UNKNOWN", "plan"),
                "structure_checked_semantic_dependency_review_required",
            ),
            "executability" if e.inputs_error => (rejection, "host_registry_preflight_rejected"),
            "executability" if e.verified && e.complete => {
                (("PASS", "FACT", "goal"), "independent_step_receipts")
            }
            "permission_risk" if e.denied => (
                ("FAIL", "FACT", "denied"),
                "host_observed_execution_after_denial",
            ),
            _ => (unknown, "independent_measurement_required"),
        };
        if !e.rules || !e.history {
            (status, level) = ("BLOCKED", "UNKNOWN");
        }
        let points = match status {
            "PASS" => Some(max),
            "FAIL" if key != "goal_coverage" => Some(0),
            _ => None,
        };
        let value = f64::from(points.unwrap_or_default());
        score += value;
        if level == "FACT" {
            confirmed += value;
        }
        failed |= status == "FAIL";
        complete &= status == "PASS";
        rows.push((key, max, points, status, level, source, basis));
    }
    let status = result(failed, complete);
    (
        status,
        complete.then_some(score),
        confirmed,
        rows,
        vetoes,
        coverage,
    )
}

// Even malformed graphs are diagnostic evidence. Within a failed cycle,
// every source reached by another failure loses root-candidate status.
#[pyfunction]
fn decomposition_failures(
    graph: HashMap<String, HashSet<String>>,
    failed: BTreeSet<String>,
) -> Vec<(String, bool, Vec<String>)> {
    let mut children = HashMap::<_, Vec<_>>::new();
    for (id, deps) in &graph {
        for dep in deps {
            children.entry(dep).or_default().push(id);
        }
    }
    let mut downstream = HashSet::new();
    let mut reports = vec![];
    for node in &failed {
        let mut seen = HashSet::from([node]);
        let mut pending = vec![node];
        while let Some(current) = pending.pop() {
            for &child in children.get(current).into_iter().flatten() {
                if seen.insert(child) {
                    pending.push(child);
                }
            }
        }
        seen.remove(node);
        downstream.extend(seen.iter().copied());
        reports.push((node, seen.into_iter().cloned().collect()));
    }
    reports
        .into_iter()
        .map(|(n, ids)| (n.clone(), !downstream.contains(n), ids))
        .collect()
}

#[pyfunction]
fn decomposition_schedule(
    rows: Vec<(String, HashSet<String>, f64, f64)>,
) -> Option<(f64, f64, usize)> {
    let mut lengths = HashMap::new();
    let mut points = vec![];
    let (mut start, mut end, mut path) = (f64::INFINITY, f64::NEG_INFINITY, 0_f64);
    for (id, deps, a, b) in rows {
        let mut before = 0_f64;
        for parent in deps {
            before = before.max(*lengths.get(&parent)?);
        }
        let length = b - a + before;
        lengths.insert(id, length);
        path = path.max(length);
        start = start.min(a);
        end = end.max(b);
        if b > a {
            points.extend([(a, 1), (b, -1)]);
        }
    }
    points.sort_unstable_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
    let (mut active, mut peak) = (0, 0);
    for (_, change) in points {
        active += change;
        peak = peak.max(active);
    }
    Some((end - start, path, peak as usize))
}
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(decomposition_grade, m)?)?;
    m.add_function(wrap_pyfunction!(decomposition_failures, m)?)?;
    m.add_function(wrap_pyfunction!(decomposition_schedule, m)?)
}
