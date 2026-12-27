//! Codex feedback/src/guardian.rs retains distinct scoped evidence. Count
//! only independent, later task families here. A score grants no authority.
use crate::memory_graph::object;
use pyo3::types::{PyBool, PyDict, PyList, PySet, PyString};
use pyo3::{intern, prelude::*};
type Value<'py> = Bound<'py, PyAny>;
type Dict<'py> = Bound<'py, PyDict>;

#[derive(Default)]
struct Family<'py> {
    failed: bool,
    pending: bool,
    confirmed: Vec<Dict<'py>>,
}

#[pyfunction]
fn recovery_score<'py>(
    rows: &Value<'py>,
    training: &Value<'py>,
    cutoff: &Value<'py>,
    parse: &Value<'py>,
) -> PyResult<(bool, f64, Vec<Dict<'py>>)> {
    let py = rows.py();
    let mut groups = Vec::<Family>::new();
    let indices = PyDict::new(py);
    if !cutoff.is_none() {
        for item in rows.try_iter()? {
            let row = item?.cast_into::<PyDict>()?;
            let key = dict_field!(&row, "root_family");
            let started = parse.call1((dict_field!(&row, "baseline_started_at"),))?;
            if !key.is_instance_of::<PyString>()
                || !key.is_truthy()?
                || key.eq(training)?
                || started.is_none()
                || started.le(cutoff)?
                || !dict_field!(&row, "baseline_success").is(PyBool::new(py, false))
            {
                continue;
            }
            let index = indices
                .call_method1(intern!(py, "setdefault"), (key, groups.len()))?
                .extract::<usize>()?;
            if index == groups.len() {
                groups.push(Family::default());
            }
            let family = &mut groups[index];
            let success = dict_field!(&row, "success");
            if success.is_instance_of::<PyBool>() {
                family.failed |= success.is(PyBool::new(py, false));
                family.confirmed.push(row);
            } else {
                family.pending = true;
            }
        }
    }
    let roots = indices.keys();
    roots.sort()?;
    let mut accepted = Vec::new();
    let mut wins = 0;
    for root in roots.iter() {
        let family = &groups[indices.as_any().get_item(&root)?.extract::<usize>()?];
        // Any confirmed failure settles this family. Success requires all siblings.
        if !family.failed && family.pending {
            continue;
        }
        let ids = PySet::empty(py)?;
        for row in &family.confirmed {
            ids.add(row.as_any().get_item(intern!(py, "run_id"))?.str()?)?;
        }
        let ids = PyList::new(py, ids.iter())?;
        ids.sort()?;
        let record = PyDict::new(py);
        record.set_item(intern!(py, "root_family"), root)?;
        record.set_item(intern!(py, "success"), !family.failed)?;
        record.set_item(intern!(py, "run_ids"), ids)?;
        accepted.push(record);
        wins += usize::from(!family.failed);
    }
    // The baseline is always failed, so the 80% floor also implies a 50% lift.
    let count = accepted.len();
    let rate = wins as f64 / count.max(1) as f64;
    Ok((count >= 2 && rate >= 0.8, rate, accepted))
}

// Wilson lower confidence bound. Called only for qualified, nonempty samples.
#[pyfunction]
fn recovery_rank(count: f64, rate: f64) -> f64 {
    let z = 1.96;
    let correction = z * z / count;
    let margin = z * ((rate * (1. - rate) + correction / 4.) / count).sqrt();
    (rate + correction / 2. - margin) / (1. + correction)
}

#[pyfunction]
fn recovery_lineage(state: &Dict<'_>, promotion: &Dict<'_>, sample: &Dict<'_>) -> PyResult<bool> {
    let candidate = sample
        .as_any()
        .get_item("candidate")?
        .get_item("candidate_id")?;
    let strategy = sample.as_any().get_item("strategy_digest")?;
    Ok(dict_field!(state, "candidate_id").eq(candidate)?
        && dict_field!(state, "policy_version").eq(dict_field!(promotion, "policy_version"))?
        && dict_field!(state, "strategy_digest").eq(&strategy)?
        && dict_field!(promotion, "strategy_digest").eq(strategy)?
        && dict_field!(promotion, "basis_digest")
            .eq(sample.as_any().get_item("basis_digest")?)?)
}

#[pyfunction]
fn recovery_baseline<'py>(
    calls: &Bound<'py, PyList>,
) -> PyResult<Option<(Value<'py>, Bound<'py, PyList>)>> {
    let mut first: Option<Value<'py>> = None;
    let py = calls.py();
    let ids = PyList::empty(py);
    for call in calls.iter() {
        let started = call.getattr(intern!(py, "started_at"))?;
        if !started.is_truthy()? || !call.getattr(intern!(py, "finished_at"))?.is_truthy()? {
            return Ok(None);
        }
        if first
            .as_ref()
            .map(|before| started.lt(before))
            .transpose()?
            .unwrap_or(true)
        {
            first = Some(started);
        }
        ids.append(call.getattr(intern!(py, "call_id"))?)?;
    }
    ids.sort()?;
    Ok(first.map(|time| (time, ids)))
}

/// Look only in the scoped snapshot. Adoption names one original source;
/// withdrawal invalidates the same method and basis across that snapshot.
#[pyfunction]
fn recovery_evidence<'p>(
    rows: &Bound<'p, PyList>,
    sample: &Dict<'p>,
    promotion: &Dict<'p>,
) -> PyResult<(bool, Bound<'p, PyList>)> {
    let py = rows.py();
    let adopted = PyList::empty(py);
    let mut invalid = false;
    let source = dict_field!(sample, "run_id");
    let strategy = dict_field!(sample, "strategy_digest");
    let basis = dict_field!(sample, "basis_digest");
    let finished = dict_field!(sample, "finished_at");
    let version = dict_field!(promotion, "policy_version");
    let candidate = dict_field!(sample, "candidate").get_item("candidate_id")?;
    for run in rows.iter() {
        let events = run.getattr(intern!(py, "events"))?;
        for event in events.cast::<PyList>()?.iter() {
            let kind = event.getattr(intern!(py, "event_type"))?;
            let withdrawal = !invalid && kind.eq(intern!(py, "recovery.strategy_withdrawn"))?;
            if !withdrawal
                && (promotion.is_empty() || !kind.eq(intern!(py, "recovery.strategy_adopted"))?)
            {
                continue;
            }
            let data = event.getattr(intern!(py, "data"))?.cast_into::<PyDict>()?;
            if !dict_field!(&data, "strategy_digest").eq(&strategy)? {
                continue;
            }
            if withdrawal {
                invalid = dict_field!(&data, "basis_digest").eq(&basis)?
                    && event.getattr(intern!(py, "created_at"))?.ge(&finished)?;
            } else if dict_field!(&data, "source_run_id").eq(&source)?
                && dict_field!(&data, "candidate_id").eq(&candidate)?
                && dict_field!(&data, "policy_version").eq(&version)?
            {
                adopted.append((&run, dict_field!(&data, "plan_version")))?;
            }
        }
    }
    Ok((invalid, adopted))
}

/// Re-evaluate a published recommendation from original evidence. Losing
/// qualification withdraws it permanently; a shadow never becomes authority.
#[pyfunction]
fn recovery_decision<'p>(
    state: &Dict<'p>,
    promotion: &Dict<'p>,
    sample: &Dict<'p>,
    score: &Dict<'p>,
    invalid: bool,
    adverse: &Value<'p>,
    missing: bool,
) -> PyResult<(Dict<'p>, &'static str)> {
    let py = state.py();
    let published = !promotion.is_empty();
    let qualified = !invalid && dict_field!(score, "qualified").is_truthy()?;
    let reason = if sample.is_empty() {
        "source_evidence_invalid"
    } else if !published {
        ""
    } else if !recovery_lineage(state, promotion, sample)? {
        "source_lineage_changed"
    } else if !adverse.is_none() && adverse.call0()?.is_truthy()? {
        "adopted_outcome_unverified"
    } else if !qualified {
        "holdout_evidence_no_longer_qualifies"
    } else if missing {
        "source_qualification_missing"
    } else {
        ""
    };
    if !reason.is_empty() {
        let result = state.copy()?;
        result.set_item("status", "withdrawn")?;
        result.set_item("withdrawn", true)?;
        result.set_item("withdrawal_reason", reason)?;
        return Ok((result, "withdraw"));
    }
    let active = published && dict_field!(state, "status").eq("active")?;
    let value = |key| {
        state
            .get_item(key)
            .map(|v| v.unwrap_or_else(|| intern!(py, "").clone().into_any()))
    };
    let result = object!(py;
        protocol: "xcagi.recovery-advice.v1",
        candidate_id: dict_field!(sample, "candidate").get_item("candidate_id")?,
        source_run_id: dict_field!(sample, "run_id"),
        strategy_digest: dict_field!(sample, "strategy_digest"),
        basis_digest: dict_field!(sample, "basis_digest"),
        advisory_only: true, decision_owner: "original_native_runtime",
        status: if qualified { "active" } else { "shadow" }, withdrawn: false,
        policy_version: value("policy_version")?,
        previous_candidate_id: value("previous_candidate_id")?,
    );
    result.update(score.as_mapping())?;
    if active {
        result.set_item("promoted_at", value("promoted_at")?)?;
    }
    Ok((result, if qualified && !active { "promote" } else { "" }))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(recovery_evidence, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_decision, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_score, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_rank, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_lineage, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_baseline, m)?)
}
