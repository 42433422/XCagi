//! A Codex PlanUpdate is an observation, never independent business evidence.
#[cfg(feature = "python")]
use pyo3::prelude::*;
use std::collections::{BTreeSet, HashMap, HashSet};
type Text = &'static str;
pub type Dimension = (String, u8, Option<u8>, Text, Text, Text, Text);
pub type Grade = (Text, Option<f64>, f64, Vec<Dimension>, [Text; 4], Text);

#[derive(Default)]
#[cfg_attr(feature = "python", derive(FromPyObject), pyo3(from_item_all))]
pub struct Evidence {
    pub rules: bool,
    pub history: bool,
    pub tampered: bool,
    pub complete: bool,
    pub incomplete: bool,
    pub inventory: bool,
    pub observed: bool,
    pub denied: bool,
    pub succeeded: bool,
    pub duplicate: bool,
    pub omitted: bool,
    pub graph_error: bool,
    pub checked: bool,
    pub inputs_error: bool,
    pub verified: bool,
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn decomposition_grade(weights: Vec<(String, u8)>, e: Evidence) -> Grade {
    let result = |fail, pass| match (fail, pass) {
        (true, _) => "FAIL",
        (_, true) => "PASS",
        _ => "BLOCKED",
    };
    let covered = e.inventory && e.complete;
    let observed = e.complete && e.observed;
    let vetoes = [
        result(e.denied, observed),
        result(e.succeeded && e.incomplete, covered),
        result(false, !e.duplicate && observed),
        result(e.incomplete && e.omitted, covered),
    ];
    let mut failed = e.tampered || !e.history || vetoes.contains(&"FAIL");
    let admissible = e.rules && e.history;
    let mut complete = admissible && vetoes.iter().all(|s| *s == "PASS");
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
        if !admissible {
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
        result(false, covered),
    )
}

// Even malformed graphs are diagnostic evidence. Within a failed cycle,
// every source reached by another failure loses root-candidate status.
#[cfg_attr(feature = "python", pyfunction)]
pub fn decomposition_failures(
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
    let mut reports = Vec::with_capacity(failed.len());
    // Share the traversal buffers across failures, even for cyclic graphs.
    let mut seen = HashSet::new();
    let mut pending = Vec::new();
    for node in &failed {
        seen.clear();
        seen.insert(node);
        let mut affected = Vec::new();
        pending.push(node);
        while let Some(current) = pending.pop() {
            for &child in children.get(current).into_iter().flatten() {
                if seen.insert(child) {
                    downstream.insert(child);
                    affected.push(child.clone());
                    pending.push(child);
                }
            }
        }
        reports.push((node, affected));
    }
    reports
        .into_iter()
        .map(|(n, ids)| (n.clone(), !downstream.contains(n), ids))
        .collect()
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn decomposition_schedule(
    rows: Vec<(String, HashSet<String>, f64, f64)>,
) -> Option<(f64, f64, usize)> {
    let mut lengths = HashMap::with_capacity(rows.len());
    let mut points = Vec::with_capacity(rows.len() * 2);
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
#[cfg(feature = "python")]
mod projection;
#[cfg(feature = "python")]
native_functions!(pub(crate) register;
    decomposition_grade, decomposition_failures, decomposition_schedule,
    projection::decomposition_snapshot, projection::decomposition_observations,
    projection::decomposition_verdict, projection::decomposition_adjustment,
);

#[test]
fn independent_success_cannot_offset_denied_execution() {
    let e = Evidence {
        rules: true,
        history: true,
        complete: true,
        inventory: true,
        observed: true,
        denied: true,
        verified: true,
        ..Default::default()
    };
    let grade = decomposition_grade(vec![("executability".into(), 90)], e);
    assert_eq!((grade.0, grade.1, grade.2), ("FAIL", None, 90.));
    let missing = decomposition_schedule(vec![("b".into(), HashSet::from(["a".into()]), 0., 1.)]);
    assert_eq!(missing, None);
}
