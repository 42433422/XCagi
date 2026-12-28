//! Only complete evidence for this manifest can bound replay (Codex ReplayCheckpoint).
//! Host batches retain duplicate findings. Model output segments require one delivery type.
#[cfg(feature = "python")]
use pyo3::{exceptions::PyValueError, prelude::*, types::PyList};
use std::collections::HashSet;

#[cfg_attr(
    feature = "python",
    derive(FromPyObject, IntoPyObject),
    pyo3(from_item_all)
)]
pub struct Review<G> {
    pub goals: Vec<G>,
    pub violations: Vec<String>,
    pub uncovered_sources: Vec<String>,
    pub feedback: String,
    #[cfg_attr(feature = "python", pyo3(default))]
    pub feedback_disposition: Option<String>,
    #[cfg_attr(feature = "python", pyo3(default))]
    pub plan_content: Option<String>,
}

impl<G> Default for Review<G> {
    fn default() -> Self {
        Self {
            goals: Vec::new(),
            violations: Vec::new(),
            uncovered_sources: Vec::new(),
            feedback: String::new(),
            feedback_disposition: None,
            plan_content: None,
        }
    }
}

pub fn merge<G>(parts: Vec<Review<G>>, segments: bool) -> Result<Review<G>, &'static str> {
    const MISMATCH: &str = "Segments disagree on the delivery type";
    if segments && parts.is_empty() {
        return Err(MISMATCH);
    }
    let mut result = Review::default();
    let mut severity = "none";
    for (index, part) in parts.into_iter().enumerate() {
        result.goals.extend(part.goals);
        result.violations.extend(part.violations);
        result.uncovered_sources.extend(part.uncovered_sources);
        if !part.feedback.is_empty() {
            if !result.feedback.is_empty() {
                result.feedback.push('\n');
            }
            result.feedback.push_str(&part.feedback);
        }
        match part.feedback_disposition.as_deref() {
            Some("blocking") => severity = "blocking",
            Some("advisory") if severity == "none" => severity = "advisory",
            Some("none" | "advisory" | "") | None => (),
            Some(_) if segments => return Err("invalid disposition"),
            _ => (),
        }
        if segments && index > 0 && result.plan_content != part.plan_content {
            return Err(MISMATCH);
        }
        if let Some(plan) = part.plan_content.filter(|p| segments || !p.is_empty()) {
            if result.plan_content.as_ref().is_some_and(|old| old != &plan) {
                result.violations.push("分批方案交付类型冲突".into());
            }
            result.plan_content = Some(plan);
        }
    }
    if segments {
        for items in [&mut result.violations, &mut result.uncovered_sources] {
            let mut seen = HashSet::new();
            items.retain(|s| seen.insert(s.clone()));
        }
    }
    result.feedback_disposition = Some(severity.into());
    Ok(result)
}

/// Both span comparisons use the same ordered manifest, including duplicates.
/// Only the versioned proof admits delivery or cache reuse.
pub fn manifest_match<E>(
    same_digest: bool,
    mut covers: impl FnMut(&'static str) -> Result<bool, E>,
    version_one: impl FnOnce() -> Result<bool, E>,
) -> Result<(bool, bool), E> {
    let matches = same_digest && covers("covered_span_ids")?;
    let exact = matches && version_one()? && covers("required_span_ids")?;
    Ok((matches, exact))
}

#[cfg(feature = "python")]
#[pyfunction]
fn merge_goal_reviews(
    parts: Vec<Review<Bound<'_, PyAny>>>,
    segments: bool,
) -> PyResult<Review<Bound<'_, PyAny>>> {
    merge(parts, segments).map_err(PyValueError::new_err)
}

#[cfg(feature = "python")]
#[pyfunction]
fn review_manifest_match(
    proof: &Bound<'_, PyAny>,
    digest: &Bound<'_, PyAny>,
    required: &Bound<'_, PyList>,
) -> PyResult<(bool, bool)> {
    let Ok(proof) = proof.cast::<pyo3::types::PyDict>() else {
        return Ok((false, false));
    };
    manifest_match(
        dict_field!(proof, "manifest_digest").eq(digest)?,
        |field| {
            proof
                .get_item(field)?
                .map_or(Ok(false), |value| value.eq(required))
        },
        || dict_field!(proof, "version").eq(1),
    )
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(merge_goal_reviews, m)?)?;
    m.add_function(wrap_pyfunction!(review_manifest_match, m)?)
}

#[cfg(test)]
#[test]
fn segment_merge_deduplicates_findings_but_not_goals() {
    let part = || Review {
        goals: vec![1],
        violations: vec!["gap".into()],
        ..Review::default()
    };
    for (segments, count) in [(false, 2), (true, 1)] {
        let merged = merge(vec![part(), part()], segments).unwrap();
        assert_eq!(merged.goals, [1, 1]);
        assert_eq!(merged.violations.len(), count);
    }
}
