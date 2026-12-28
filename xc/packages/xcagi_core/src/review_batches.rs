//! Only complete evidence for this manifest can bound replay (Codex ReplayCheckpoint).
//! Host batches retain duplicate findings. Model output segments require one delivery type.
use pyo3::{exceptions::PyValueError, prelude::*, types::PyList};
use std::collections::HashSet;

#[derive(FromPyObject, IntoPyObject, Default)]
#[pyo3(from_item_all)]
struct Review<'py> {
    goals: Vec<Bound<'py, PyAny>>,
    violations: Vec<String>,
    uncovered_sources: Vec<String>,
    feedback: String,
    #[pyo3(default)]
    feedback_disposition: Option<String>,
    #[pyo3(default)]
    plan_content: Option<String>,
}

#[pyfunction]
fn merge_goal_reviews(parts: Vec<Review<'_>>, segments: bool) -> PyResult<Review<'_>> {
    let mismatch = || PyValueError::new_err("Segments disagree on the delivery type");
    if segments && parts.is_empty() {
        return Err(mismatch());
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
            Some(_) if segments => return Err(PyValueError::new_err("invalid disposition")),
            _ => (),
        }
        if segments && index > 0 && result.plan_content != part.plan_content {
            return Err(mismatch());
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

// Legacy labels only require coverage. Current delivery and cache reuse require
// the versioned proof, with the exact ordered sequence including duplicates.
#[pyfunction]
fn review_manifest_match(
    proof: &Bound<'_, PyAny>,
    digest: &Bound<'_, PyAny>,
    required: &Bound<'_, PyList>,
) -> PyResult<(bool, bool)> {
    let Ok(proof) = proof.cast::<pyo3::types::PyDict>() else {
        return Ok((false, false));
    };
    let matches = dict_field!(proof, "manifest_digest").eq(digest)?
        && dict_field!(proof, "covered_span_ids").eq(required)?;
    let exact = matches
        && dict_field!(proof, "version").eq(1)?
        && dict_field!(proof, "required_span_ids").eq(required)?;
    Ok((matches, exact))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(merge_goal_reviews, m)?)?;
    m.add_function(wrap_pyfunction!(review_manifest_match, m)?)
}
