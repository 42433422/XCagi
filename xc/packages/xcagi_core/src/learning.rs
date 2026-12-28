//! Codex feedback/src/guardian.rs retains distinct scoped evidence. Count
//! only independent, later task families here. A score grants no authority.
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

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(recovery_score, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_rank, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_lineage, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_baseline, m)?)
}
