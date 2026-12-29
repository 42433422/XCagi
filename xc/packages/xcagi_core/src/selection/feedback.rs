//! Bounded, identity-bound feedback as in Codex guardian_feedback.
//! Only current original receipts can label XCAGI's proposed policy change.
use crate::{context::View, plan::Record};
use std::collections::{BTreeMap, HashMap, HashSet};

pub type Reason = &'static str;
const HISTORY: [&str; 4] = [
    "model_version",
    "environment_version",
    "budget_digest",
    "judge_version",
];

pub fn history_match<V: View>(state: &V, row: Option<&V>) -> Result<bool, V::Error> {
    let goal = state.field("goal_comparison_digest")?;
    if !goal.is_string() {
        return Ok(false);
    }
    let expected = state.field("evaluation_context")?;
    let actual = match row {
        Some(r) => {
            if !goal.same(&r.field("goal_comparison_digest")?)?
                || !state
                    .field("policy_version")?
                    .same(&r.field("policy_version")?)?
            {
                return Ok(false);
            }
            Some(r.field("evaluation_context")?)
        }
        None => None,
    };
    for key in HISTORY {
        let value = expected.field(key)?;
        if !value.is_string() || !value.truthy()? {
            return Ok(false);
        }
        if let Some(ref context) = actual {
            if !value.same(&context.field(key)?)? {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

pub type Pairs<V> = BTreeMap<String, (V, V)>;

/// Loader owns SQL and scope checks. Never read a cohort before checking its bound.
pub fn paired_cases<V: View, E: From<V::Error>>(
    ids: [V; 2],
    mut load: impl FnMut(&V) -> Result<V, E>,
    reject: impl Fn(Reason) -> E,
) -> Result<Pairs<V>, E> {
    let mut cohorts = [BTreeMap::new(), BTreeMap::new()];
    let mut seen = HashSet::new();
    let mut overlap = false;
    for (batch, cohort) in ids.iter().zip(&mut cohorts) {
        let invalid = || reject("selection_cohort_invalid");
        let rows = batch.list().ok_or_else(invalid)?;
        if !(1..=64).contains(&rows.len()) {
            return Err(invalid());
        }
        let mut unique = indexmap::IndexMap::new();
        for id in rows {
            let key = id.string().filter(|s| !s.is_empty()).ok_or_else(invalid)?;
            if unique.insert(key.to_owned(), id.clone()).is_some() {
                return Err(invalid());
            }
            overlap |= !seen.insert(key.to_owned());
        }
        for id in unique.into_values() {
            let row = load(&id)?;
            let context = row.field("evaluation_context")?;
            let case = context.field("case_id")?;
            let data = context.field("dataset_digest")?;
            let incomplete = || reject("selection_cohort_context_incomplete");
            let key = case
                .string()
                .filter(|v| !v.is_empty())
                .ok_or_else(incomplete)?;
            if !history_match(&row, None)?
                || !data.is_string()
                || !data.truthy()?
                || cohort.insert(key.to_owned(), row).is_some()
            {
                return Err(incomplete());
            }
        }
    }
    let [baseline, candidate] = cohorts;
    if overlap || baseline.keys().ne(candidate.keys()) {
        return Err(reject("selection_cohort_cases_changed"));
    }
    let mut pairs = BTreeMap::new();
    for ((key, a), b) in baseline.into_iter().zip(candidate.into_values()) {
        let old = a.field("evaluation_context")?;
        let new = b.field("evaluation_context")?;
        if !a
            .field("goal_comparison_digest")?
            .same(&b.field("goal_comparison_digest")?)?
        {
            return Err(reject("selection_cohort_context_changed"));
        }
        for field in HISTORY.into_iter().chain(["dataset_digest"]) {
            if !old.field(field)?.same(&new.field(field)?)? {
                return Err(reject("selection_cohort_context_changed"));
            }
        }
        pairs.insert(key, (a, b));
    }
    Ok(pairs)
}

/// Authenticate before deduplication, including replayed observations.
pub fn observations<V: View, E: From<V::Error>>(
    rows: &V,
    mut digest: impl FnMut(&V) -> Result<V, E>,
    reject: impl Fn(Reason) -> E,
) -> Result<Vec<V>, E> {
    let items = rows
        .list()
        .ok_or_else(|| reject("selection_observation_changed"))?;
    if items.len() > 256 {
        return Err(reject("selection_calibration_window_exceeded"));
    }
    let mut seen = indexmap::IndexMap::<String, V>::new();
    for row in items {
        let id = row.field("observation_id")?;
        if !id.is_string() || !id.truthy()? || !id.same(&digest(&row)?)? {
            return Err(reject("selection_observation_changed"));
        }
        let decision = row.field("decision_id")?;
        let key = decision
            .string()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| reject("selection_observation_identity_missing"))?;
        if let Some(previous) = seen.insert(key.to_owned(), row.clone()) {
            if !previous.same(&row)? {
                return Err(reject("selection_conflicting_observation"));
            }
        }
    }
    Ok(seen.into_values().collect())
}

#[derive(Default)]
pub struct Effects {
    pub reads: Vec<String>,
    pub success: Option<bool>,
    pub reason: Reason,
    pub unknown: bool,
}

pub struct Evidence<V> {
    pub verified: V,
    pub accepted: bool,
    pub selected: HashSet<String>,
    pub nodes: HashSet<String>,
}

/// The latest receipt binds a step. A read can cover a prefix but never replace a verified effect.
pub fn classify<V: Record>(
    status: &str,
    evidence: Evidence<V>,
    calls: &V,
    steps: &V,
    mut unknown: impl FnMut(&V) -> Result<bool, V::Error>,
    mut approve: impl FnMut(&V, &V, bool) -> Result<bool, V::Error>,
) -> Result<Effects, V::Error> {
    let attr = |v: &V, k| Ok::<_, V::Error>(v.attribute(k)?.unwrap_or_else(|| v.null()));
    let mut result = Effects::default();
    let mut latest = HashMap::new();
    for call in calls.list().into_iter().flatten() {
        if let Some(step) = attr(&call, "step_id")?.string() {
            latest.insert(step.to_owned(), call);
        }
    }
    let mut failed = HashMap::new();
    let mut pending: HashSet<_> = evidence.nodes.iter().map(String::as_str).collect();
    let has_effect = !pending.is_empty() && !evidence.selected.is_empty();
    for item in evidence.verified.list().into_iter().flatten() {
        if let Some(node) = item.field("node_id")?.string() {
            pending.remove(node);
        }
    }
    for step in steps.list().into_iter().flatten() {
        let step_id = attr(&step, "step_id")?;
        let Some(key) = step_id.string() else {
            continue;
        };
        let state = attr(&step, "status")?;
        if state.equals("failed")? {
            failed.insert(key.to_owned(), step);
            continue;
        }
        let Some(call) = latest.get(key) else {
            continue;
        };
        if !state.equals("completed")? || !attr(call, "status")?.equals("completed")? {
            continue;
        }
        let id = attr(call, "call_id")?;
        let Some(id) = id.string().filter(|s| evidence.selected.contains(*s)) else {
            continue;
        };
        let metadata = attr(call, "metadata")?;
        if metadata
            .field("verification_contract")?
            .field("read_only")?
            .is_true()
            && metadata
                .field("verification")?
                .field("status")?
                .equals("not_required")?
            && approve(&step, call, true)?
        {
            result.reads.push(id.to_owned());
            if let Some(node) = attr(call, "node_id")?.string() {
                pending.remove(node);
            }
        }
    }
    result.reads.sort_unstable();
    result.unknown =
        calls.any(|call| Ok(attr(&call, "status")?.equals("running")? || unknown(&call)?))?;
    result.reason = match status {
        _ if result.unknown => "selection_outcome_unknown",
        "completed" | "failed" if !has_effect => "selection_new_effect_missing",
        "completed" if evidence.accepted && evidence.verified.truthy()? && pending.is_empty() => {
            result.success = Some(true);
            ""
        }
        "failed"
            if calls.any(|call| {
                let key = attr(&call, "step_id")?;
                let Some(key) = key.string() else {
                    return Ok(false);
                };
                let Some(step) = failed.get(key) else {
                    return Ok(false);
                };
                Ok(latest.get(key).is_some_and(|v| v.identical(&call))
                    && attr(&call, "call_id")?
                        .string()
                        .is_some_and(|v| evidence.selected.contains(v))
                    && attr(&call, "node_id")?
                        .string()
                        .is_some_and(|v| evidence.nodes.contains(v))
                    && attr(&call, "status")?.equals("failed")?
                    && approve(step, &call, false)?)
            })? =>
        {
            result.success = Some(false);
            ""
        }
        "completed" | "failed" => "selection_result_unverified",
        _ => "selection_outcome_pending",
    };
    Ok(result)
}

use super::{Bin, Calibration};

/// Keep original numeric values until the host computes a mixed integer/float mean.
pub fn calibration<N, E>(
    samples: impl IntoIterator<Item = (bool, Option<(f64, N, N)>)>,
    mut mean: impl FnMut(Vec<N>) -> Result<f64, E>,
) -> Result<Calibration, E> {
    let mut bins = BTreeMap::<usize, (Vec<N>, usize)>::new();
    let mut errors = Vec::new();
    let (mut n, mut wins) = (0usize, 0usize);
    for (label, forecast) in samples {
        n += 1;
        wins += usize::from(label);
        let Some((p, value, error)) = forecast else {
            continue;
        };
        let (values, hits) = bins.entry(((p * 10.) as usize).min(9)).or_default();
        values.push(value);
        *hits += usize::from(label);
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

#[cfg(feature = "python")]
pub(super) mod python {
    use super::super::{paired_delta, plan_calibration};
    use super::*;
    use pyo3::{
        prelude::*,
        types::{PyBool, PyDict, PyList, PySet},
    };
    type Obj<'py> = Bound<'py, PyAny>;
    fn error(reject: &Obj<'_>, reason: Reason) -> PyErr {
        match reject.call1((reason,)) {
            Ok(value) => PyErr::from_value(value),
            Err(e) => e,
        }
    }
    #[pyfunction]
    fn selection_history_match<'py>(state: &Obj<'py>, row: Option<&Obj<'py>>) -> PyResult<bool> {
        history_match(state, row)
    }
    #[pyfunction]
    fn selection_calibration<'py>(
        rows: &Obj<'py>,
        digest: &Obj<'py>,
        reject: &Obj<'py>,
    ) -> PyResult<(usize, usize, Calibration)> {
        let unique = observations(
            rows,
            |r| {
                let source = r.cast::<PyDict>()?.copy()?;
                source.del_item("observation_id")?;
                digest.call1((source,))
            },
            |reason| error(reject, reason),
        )?;
        let mut samples = Vec::new();
        for row in &unique {
            let label = row.field("success")?;
            if let Ok(label) = label.cast_into_exact::<PyBool>() {
                samples.push((
                    label,
                    row.field("predictions")?
                        .field("success_probability")?
                        .field("value")?,
                ));
            }
        }
        Ok((unique.len(), samples.len(), plan_calibration(samples)?))
    }
    #[pyfunction]
    fn selection_pairs<'py>(
        baseline: Obj<'py>,
        candidate: Obj<'py>,
        load: &Obj<'py>,
        reject: &Obj<'py>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let pairs = paired_cases(
            [baseline, candidate],
            |id| load.call1((id,)),
            |reason| error(reject, reason),
        )?;
        let columns = |key| {
            pairs
                .values()
                .map(|(a, b)| Ok((a.field(key)?, b.field(key)?)))
                .collect::<PyResult<Vec<_>>>()
        };
        let delta = |key| {
            paired_delta(
                columns(key)?
                    .into_iter()
                    .map(|(a, b)| ((!a.is_none()).then_some(a), (!b.is_none()).then_some(b)))
                    .collect(),
                key != "success",
            )
        };
        let (labeled, rate) = delta("success")?;
        let result = PyDict::new(load.py());
        result.set_item(
            "status",
            if labeled == pairs.len() {
                "comparable"
            } else {
                "incomplete"
            },
        )?;
        result.set_item("case_ids", pairs.keys().collect::<Vec<_>>())?;
        result.set_item("pairs", pairs.len())?;
        result.set_item("labeled_pairs", labeled)?;
        result.set_item("success_rate_delta", rate)?;
        result.set_item("cost_units_delta", delta("cost_units")?.1)?;
        result.set_item("duration_ms_delta", delta("duration_ms")?.1)?;
        result.set_item(
            "evidence",
            columns("observation_id")?
                .into_iter()
                .map(|(a, b)| vec![a, b])
                .collect::<Vec<_>>(),
        )?;
        Ok(result)
    }
    type EffectReport = (Vec<String>, bool, Option<bool>, Reason);
    #[pyfunction]
    fn selection_effect<'py>(
        run: &Obj<'py>,
        steps: &Obj<'py>,
        evidence: (Obj<'py>, bool, HashSet<String>, HashSet<String>),
        unknown: &Obj<'py>,
        approve: &Obj<'py>,
    ) -> PyResult<EffectReport> {
        let (verified, accepted, selected, nodes) = evidence;
        let result = classify(
            run.getattr("status")?.extract()?,
            Evidence {
                verified,
                accepted,
                selected,
                nodes,
            },
            &run.getattr("tool_calls")?,
            steps,
            |c| unknown.call1((c,))?.is_truthy(),
            |s, c, r| approve.call1((s, c, r))?.is_truthy(),
        )?;
        Ok((result.reads, result.unknown, result.success, result.reason))
    }
    type Dict<'py> = Bound<'py, PyDict>;
    type Quality<'py> = (Dict<'py>, Vec<Dict<'py>>, Reason, Vec<String>);

    /// Use the original composite keys and proposal objects, including Python's
    /// exact equality and the host's canonical digest. Never join by node alone.
    #[pyfunction]
    fn strategy_quality<'py>(
        ledger: &Obj<'py>,
        state: &Obj<'py>,
        status: &str,
        digest: &Obj<'py>,
        reject: &Obj<'py>,
        observe: &Obj<'py>,
    ) -> PyResult<Quality<'py>> {
        use crate::goal_admission::CheckpointFields;
        let py = ledger.py();
        let empty = PyList::empty(py);
        let batches = ledger.call_method1("get", ("batches", &empty))?;
        let Some(batches) = batches.list() else {
            return Err(error(reject, "Candidate batches must be a list"));
        };
        let rows = |value: Obj<'py>| {
            if value.is_truthy()? {
                value.try_iter()
            } else {
                empty.as_any().try_iter()
            }
        };
        let candidates = PyDict::new(py);
        let results = PyDict::new(py);
        for batch in batches {
            let key_for = |obj: &Obj<'py>| -> PyResult<_> {
                Ok((batch.get_item("batch_id")?, obj.get_item("candidate_id")?))
            };
            let proposals = batch.call_method1("get", ("candidates", &empty))?;
            for item in proposals.try_iter()? {
                let candidate = item?;
                let key = key_for(&candidate)?;
                if candidates.contains(&key)? {
                    return Err(error(reject, "Duplicate candidate identity"));
                }
                candidates.set_item(key, (&batch, candidate))?;
            }
            for item in rows(batch.read("results")?)? {
                let result = item?;
                let key = key_for(&result)?;
                if !candidates.contains(&key)? || results.contains(&key)? {
                    return Err(error(reject, "Unbound candidate assessment"));
                }
                results.set_item(key, result)?;
            }
        }
        let version = state.call_method1("get", ("version", 0))?;
        let mut links = Vec::new();
        let committed = PySet::empty(py)?;
        let nodes = PySet::empty(py)?;
        let pending = "pending".into_pyobject(py)?.into_any();
        let assessment = |key: &Obj<'py>| match results.get_item(key)? {
            Some(r) => r.call_method1("get", ("status", &pending)),
            None => Ok(pending.clone()),
        };
        for item in rows(state.read("history")?)? {
            let row = item?;
            let selected = row.read("selected_strategy")?;
            let id = selected.optional("batch_id")?;
            let cid = selected.optional("candidate_id")?;
            let key = (&id, &cid).into_pyobject(py)?.into_any();
            let Some(pair) = candidates.get_item(&key)? else {
                continue;
            };
            let (batch, candidate): (Obj, Obj) = pair.extract()?;
            if row.read("base_version")?.ne(batch.read("base_version")?)?
                || row.read("proposal")?.ne(candidate.read("revision")?)?
                || selected
                    .optional("candidate_digest")?
                    .ne(digest.call1((&candidate,))?)?
                || selected
                    .optional("context_digest")?
                    .ne(batch.read("context_digest")?)?
                || !assessment(&key)?.equals("viable")?
            {
                continue;
            }
            committed.add(key)?;
            let revision = row.read("version")?;
            if revision.eq(&version)? {
                let plan = candidate.get_item("revision")?;
                for node in plan.get_item("nodes")?.try_iter()? {
                    nodes.add(node?.get_item("node_id")?)?;
                }
            }
            let link = PyDict::new(py);
            link.set_item("batch_id", id)?;
            link.set_item("candidate_id", cid)?;
            link.set_item("plan_version", revision)?;
            links.push(link);
        }
        let mut totals = [0usize; 5];
        for (key, pair) in candidates.iter() {
            let label = assessment(&key)?;
            let batch = pair.get_item(0)?;
            let bucket = match label.string() {
                _ if committed.contains(&key)? => 4,
                Some("rejected") => 1,
                _ if batch.read("base_version")?.ne(&version)? => 2,
                Some("stale") => 2,
                Some("viable") => 0,
                Some("pending") => 3,
                _ => return Err(error(reject, "Unknown candidate status")),
            };
            totals[bucket] += 1;
        }
        let counts = PyDict::new(py);
        counts.set_item("total", candidates.len())?;
        let names = ["viable", "rejected", "stale", "pending", "committed"];
        for (key, count) in names.into_iter().zip(totals) {
            counts.set_item(key, count)?;
        }
        let (unknown, accepted, mut calls): (bool, bool, Vec<String>) =
            observe.call1((nodes,))?.extract()?;
        calls.sort();
        let outcome = match status {
            _ if unknown => "unknown",
            "completed" if accepted && !calls.is_empty() => "verified_local_effect",
            "completed" => "unverified",
            "failed" => "failed",
            _ => "pending",
        };
        Ok((counts, links, outcome, calls))
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(strategy_quality, m)?)?;
        m.add_function(wrap_pyfunction!(selection_history_match, m)?)?;
        m.add_function(wrap_pyfunction!(selection_calibration, m)?)?;
        m.add_function(wrap_pyfunction!(selection_pairs, m)?)?;
        m.add_function(wrap_pyfunction!(selection_effect, m)?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    type Error = Box<dyn std::error::Error>;

    #[test]
    fn frozen_pairs_are_ordered_and_invalid_windows_do_not_read_sql() {
        let context = json!({"model_version":"v","environment_version":"prod","judge_version":"v",
            "budget_digest":"budget","dataset_digest":"test","case_id":"case"});
        let row = json!({"goal_comparison_digest":"g","evaluation_context":context});
        let before = json!(["old"]);
        let after = json!(["new"]);
        let invalid = json!(["old", "old"]);
        let reject = |reason: Reason| -> Error { reason.into() };
        let pairs = paired_cases([&before, &after], |_| Ok(&row), reject).unwrap();
        assert_eq!(pairs.keys().next().unwrap(), "case");
        let blocked =
            paired_cases([&invalid, &after], |_| panic!("invalid SQL lookup"), reject).unwrap_err();
        assert_eq!(blocked.to_string(), "selection_cohort_invalid");
        let tampered = json!([{"decision_id":"d","observation_id":"forged"}]);
        let blocked = observations(&&tampered, |_| Ok(&row), reject).unwrap_err();
        assert_eq!(blocked.to_string(), "selection_observation_changed");
    }

    #[test]
    fn stale_failure_is_not_a_negative_label_and_running_is_never_final() {
        let failed = json!({"step_id":"x","node_id":"n","call_id":"c","status":"failed"});
        let retry = json!({"step_id":"x","node_id":"n","call_id":"d","status":"running"});
        for (calls, expected, reason) in [
            (json!([failed]), Some(false), ""),
            (json!([failed, retry]), None, "selection_outcome_unknown"),
            (
                json!([failed,{"step_id":"x","status":"completed"}]),
                None,
                "selection_result_unverified",
            ),
        ] {
            let data = Evidence {
                verified: &json!([]),
                accepted: false,
                selected: HashSet::from(["c".into()]),
                nodes: HashSet::from(["n".into()]),
            };
            let result = classify(
                "failed",
                data,
                &&calls,
                &&json!([failed]),
                |_| Ok(false),
                |_, _, _| Ok(true),
            )
            .unwrap();
            assert_eq!((result.success, result.reason), (expected, reason));
        }
    }
}
