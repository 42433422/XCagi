//! Bounded feedback evidence as in Codex feedback/src/guardian.rs.
//! XCAGI observations are preferences only. They never confer promotion authority.
use std::collections::BTreeSet;

pub const ALLOWED: [&str; 6] = [
    "routing_policy",
    "skill_description",
    "slot_schema",
    "soft_constraints",
    "prompt_template",
    "attention_weights",
];
pub const DENIED: [&str; 6] = [
    "processor_topology",
    "permission_boundary",
    "payment_side_effect",
    "inventory_side_effect",
    "source_code",
    "cognitive_architecture",
];
pub const STAGES: [&str; 5] = ["proposed", "shadow", "canary", "promoted", "rejected"];

pub fn feedback_preference(
    kind: &str,
    success: bool,
    confidence: f64,
    sla_hit: Option<bool>,
) -> f64 {
    let (ok, yes, no) = match kind {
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

pub fn reflection_transition(
    stage: &str,
    target: &str,
    permitted: bool,
    soft: bool,
    write: &str,
) -> Option<&'static str> {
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

pub fn reflex_signature(text: &str) -> String {
    let end = text.char_indices().nth(50).map_or(text.len(), |(i, _)| i);
    let prefix = &text[..end];
    signature(prefix, prefix.chars().count())
}

fn signature(prefix: &str, len: usize) -> String {
    let bin = match len {
        0 => return String::new(),
        1..=5 => "short",
        6..=20 => "medium",
        _ => "long",
    };
    let words = prefix
        .split(|c: char| !c.is_ascii_alphabetic())
        .filter(|w| w.len() >= 2)
        .map(str::to_ascii_lowercase);
    let han = prefix
        .chars()
        .filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c))
        .map(|c| c.to_string());
    let tokens: BTreeSet<_> = words.chain(han).collect();
    tokens.into_iter().take(3).collect::<Vec<_>>().join("|") + "::" + bin
}

/// Ties retain the first action encountered. Missing actions do not vote.
pub fn preferred_action<A>(
    counts: impl IntoIterator<Item = (A, usize)>,
) -> Option<(A, usize, f64)> {
    let (mut winner, mut best, mut total) = (None, 0, 0);
    for (action, count) in counts {
        if count > best {
            winner = Some(action);
            best = count;
        }
        total += count;
    }
    winner.map(|action| (action, total, best as f64 / total as f64))
}

#[test]
fn pending_writes_and_unauthorized_promotions_stay_blocked() {
    let promote = |stage, authorized, write| {
        reflection_transition(stage, "promoted", authorized, true, write)
    };
    assert_eq!(promote("canary", true, "pending"), None);
    assert_eq!(promote("canary", false, ""), Some("blocked"));
    assert_eq!(promote("proposed", true, ""), None);
    assert_eq!(preferred_action([("B", 2), ("A", 2)]), Some(("B", 4, 0.5)));
    assert_eq!(reflex_signature("查ABC 价"), "abc|价|查::medium");
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{ALLOWED, DENIED, STAGES};
    use indexmap::IndexMap;
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyFloat, PyFrozenSet, PyList, PySlice, PyString, PyTuple},
    };
    use std::cmp::Reverse;

    type Obj<'py> = Bound<'py, PyAny>;

    #[pyfunction]
    fn feedback_preference(
        kind: &Obj<'_>,
        success: bool,
        confidence: f64,
        sla_hit: Option<bool>,
    ) -> f64 {
        let kind = kind.extract().unwrap_or_default();
        super::feedback_preference(kind, success, confidence, sla_hit)
    }

    #[pyfunction]
    fn reflection_transition(
        current: &Obj<'_>,
        target: &str,
        permitted: bool,
        soft: bool,
        write: &Obj<'_>,
    ) -> Option<&'static str> {
        let current = current.extract().unwrap_or_default();
        let write = write.extract().unwrap_or_default();
        super::reflection_transition(current, target, permitted, soft, write)
    }

    #[pyfunction]
    fn reflex_signature(text: &Bound<'_, PyString>) -> PyResult<String> {
        let len = text.len()?;
        if len == 0 {
            return Ok(String::new());
        }
        if len <= 50 && text.is_exact_instance_of::<PyString>() {
            return Ok(super::signature(&text.to_string_lossy(), len));
        }
        let prefix = text
            .get_item(PySlice::new(text.py(), 0, 50, 1))?
            .cast_into::<PyString>()?;
        Ok(super::signature(&prefix.to_string_lossy(), len))
    }

    fn label<'py>(
        row: &Bound<'py, PyDict>,
        keys: [&Bound<'py, PyString>; 2],
    ) -> PyResult<Option<Bound<'py, PyString>>> {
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
        let mut groups = IndexMap::<_, Vec<_>>::new();
        let labels = [intern!(py, "text"), intern!(py, "query")];
        let actions = [intern!(py, "action"), intern!(py, "processor_type")];
        for row in records.iter() {
            let row = row.cast_into::<PyDict>()?;
            if let Some(text) = label(&row, labels)? {
                groups
                    .entry(reflex_signature(&text)?)
                    .or_default()
                    .push((row, text));
            }
        }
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
            let (mut sla, mut successes) = (0usize, 0usize);
            for (row, text) in rows {
                if let Some(action) = label(&row, actions)? {
                    let prior = distribution
                        .get_item(&action)?
                        .map_or(Ok(0), |v| v.extract::<usize>())?;
                    distribution.set_item(action, prior + 1)?;
                }
                if let Some(latency) = row.get_item(intern!(py, "latency_ms"))? {
                    if latency.is_truthy()? {
                        latencies.append(py.get_type::<PyFloat>().call1((latency,))?)?;
                    }
                }
                let flag = |key: &Bound<'_, PyString>| {
                    row.get_item(key)?.map_or(Ok(true), |v| v.is_truthy())
                };
                sla += usize::from(flag(intern!(py, "sla_hit"))?);
                successes += usize::from(flag(intern!(py, "success"))?);
                if examples.len() < 3 {
                    examples.push(text.get_item(&sample)?);
                }
            }
            let counts = distribution
                .iter()
                .map(|(action, n)| Ok((action, n.extract::<usize>()?)))
                .collect::<PyResult<Vec<_>>>()?;
            let Some((action, total, confidence)) = super::preferred_action(counts) else {
                continue;
            };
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
}
