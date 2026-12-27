//! Bounded feedback evidence as in Codex feedback/src/guardian.rs.
//! XCAGI observations are preferences only. They never confer promotion authority.
use pyo3::{
    prelude::*,
    types::{PyDict, PyFloat, PyFrozenSet, PyList, PySlice, PyString, PyTuple},
};
use std::{
    cmp::Reverse,
    collections::{BTreeSet, HashMap},
};

const ALLOWED: [&str; 6] = [
    "routing_policy",
    "skill_description",
    "slot_schema",
    "soft_constraints",
    "prompt_template",
    "attention_weights",
];
const DENIED: [&str; 6] = [
    "processor_topology",
    "permission_boundary",
    "payment_side_effect",
    "inventory_side_effect",
    "source_code",
    "cognitive_architecture",
];
const STAGES: [&str; 5] = ["proposed", "shadow", "canary", "promoted", "rejected"];

#[pyfunction]
fn feedback_preference(
    kind: &Bound<'_, PyAny>,
    success: bool,
    confidence: f64,
    sla_hit: Option<bool>,
) -> f64 {
    let (ok, yes, no) = match kind.extract::<&str>().unwrap_or_default() {
        "user_correction" => (success, 0.9, 0.1),
        "task_outcome" => (success, 0.85, 0.2),
        _ => (sla_hit.unwrap_or(success), 0.7, 0.3),
    };
    // Python min(0.1, NaN) retains the first argument.
    let delta = if confidence.is_nan() {
        0.1
    } else {
        ((confidence - 0.5) * 0.2).clamp(-0.1, 0.1)
    };
    ((if ok { yes } else { no }) + delta).clamp(0., 1.)
}

#[pyfunction]
fn reflection_transition(
    current: &Bound<'_, PyAny>,
    target: &str,
    permitted: bool,
    soft: bool,
    write: &Bound<'_, PyAny>,
) -> Option<&'static str> {
    let stage = current.extract::<&str>().unwrap_or_default();
    let write = write.extract::<&str>().unwrap_or_default();
    match stage {
        _ if write == "pending" || !STAGES.contains(&target) => None,
        "promoted" if soft && write != "applied" => None,
        _ if stage == target => Some("existing"),
        "promoted" | "rejected" => None,
        _ if !permitted => Some("blocked"),
        _ if target == "rejected" || STAGES.windows(2).any(|w| w == [stage, target]) => {
            Some("advance")
        }
        _ => None,
    }
}

#[pyfunction]
fn reflex_signature(text: &Bound<'_, PyString>) -> PyResult<String> {
    let len = text.len()?;
    if len == 0 {
        return Ok(String::new());
    }
    let bin = match len {
        1..=5 => "short",
        6..=20 => "medium",
        _ => "long",
    };
    let prefix = text
        .get_item(PySlice::new(text.py(), 0, 50, 1))?
        .cast_into::<PyString>()?;
    let prefix = prefix.to_string_lossy();
    let words = prefix
        .split(|c: char| !c.is_ascii_alphabetic())
        .filter(|w| w.len() >= 2)
        .map(str::to_ascii_lowercase);
    let han = prefix
        .chars()
        .filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c))
        .map(|c| c.to_string());
    let tokens: BTreeSet<_> = words.chain(han).collect();
    Ok(tokens.into_iter().take(3).collect::<Vec<_>>().join("|") + "::" + bin)
}

fn label<'py>(row: &Bound<'py, PyDict>, keys: [&str; 2]) -> PyResult<Option<Bound<'py, PyString>>> {
    for key in keys {
        if let Some(v) = row.get_item(key)? {
            if v.is_truthy()? {
                return Ok(Some(v.str()?));
            }
        }
    }
    Ok(None)
}

type Pattern<'py> = (
    String,
    Bound<'py, PyAny>,
    usize,
    f64,
    f64,
    f64,
    f64,
    Vec<Bound<'py, PyAny>>,
    Bound<'py, PyDict>,
);

#[pyfunction]
fn mine_reflexes<'py>(
    records: &Bound<'py, PyList>,
    minimum: &Bound<'py, PyAny>,
    threshold: &Bound<'py, PyAny>,
) -> PyResult<Vec<Pattern<'py>>> {
    let py = records.py();
    let mut groups = HashMap::<_, Vec<_>>::new();
    for (i, row) in records.iter().enumerate() {
        let row = row.cast_into::<PyDict>()?;
        if let Some(text) = label(&row, ["text", "query"])? {
            groups
                .entry(reflex_signature(&text)?)
                .or_default()
                .push((i, row, text));
        }
    }
    let mut groups: Vec<_> = groups.into_iter().collect();
    groups.sort_unstable_by_key(|(_, rows)| rows[0].0);
    let mut patterns = Vec::new();
    let sum = py.import("builtins")?.getattr("sum")?;
    let sample = PySlice::new(py, 0, 100, 1);
    for (signature, rows) in groups {
        if minimum.gt(rows.len())? {
            continue;
        }
        let count = rows.len() as f64;
        let distribution = PyDict::new(py);
        let latencies = PyList::empty(py);
        let mut examples = Vec::new();
        let (mut total, mut sla, mut successes) = (0usize, 0usize, 0usize);
        for (_, row, text) in rows {
            if let Some(action) = label(&row, ["action", "processor_type"])? {
                let prior = distribution
                    .call_method1("get", (&action, 0))?
                    .extract::<usize>()?;
                distribution.set_item(action, prior + 1)?;
                total += 1;
            }
            if let Some(latency) = row.get_item("latency_ms")? {
                if latency.is_truthy()? {
                    latencies.append(py.get_type::<PyFloat>().call1((latency,))?)?;
                }
            }
            let flag = |key: &str| row.get_item(key)?.map_or(Ok(true), |v| v.is_truthy());
            sla += usize::from(flag("sla_hit")?);
            successes += usize::from(flag("success")?);
            if examples.len() < 3 {
                examples.push(text.get_item(&sample)?);
            }
        }
        let mut best = None;
        let mut top = 0;
        for (action, n) in distribution.iter() {
            let n = n.extract::<usize>()?;
            if n > top {
                top = n;
                best = Some(action);
            }
        }
        let Some(action) = best else {
            continue;
        };
        let confidence = top as f64 / total as f64;
        if threshold.le(confidence)? {
            let average = sum.call1((latencies,))?.extract::<f64>()? / count;
            patterns.push((
                signature,
                action,
                total,
                confidence,
                average,
                sla as f64 / count,
                successes as f64 / count,
                examples,
                distribution,
            ));
        }
    }
    patterns.sort_by_key(|p| Reverse(p.2));
    Ok(patterns)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("REFLECT_WHITELIST", PyFrozenSet::new(m.py(), ALLOWED)?)?;
    m.add("REFLECT_DENYLIST", PyFrozenSet::new(m.py(), DENIED)?)?;
    m.add("REFLECTION_STAGES", PyTuple::new(m.py(), STAGES)?)?;
    m.add_function(wrap_pyfunction!(feedback_preference, m)?)?;
    m.add_function(wrap_pyfunction!(reflection_transition, m)?)?;
    m.add_function(wrap_pyfunction!(reflex_signature, m)?)?;
    m.add_function(wrap_pyfunction!(mine_reflexes, m)?)
}
