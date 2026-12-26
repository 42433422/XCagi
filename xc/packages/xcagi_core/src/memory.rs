//! MemoryV2 lexical overlap and retrieval ranking. One query serves all active hits.
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyBytes, PyDict, PyList, PyString},
};
use std::collections::HashSet;

#[cfg(feature = "python")]
type Ranked<'py> = (Bound<'py, PyDict>, f64, f64, f64, f64);

#[cfg_attr(feature = "python", pyclass(module = "xcagi_core", frozen))]
pub struct MemoryQuery(HashSet<String>);

impl MemoryQuery {
    pub fn new(text: &str) -> Self {
        let words = text
            .split(|c: char| c != '_' && !c.is_ascii_alphanumeric())
            .filter(|word| !word.is_empty())
            .map(str::to_ascii_lowercase);
        // MemoryV2 pairs all neighboring Han characters after excluding non-Han.
        let han: Vec<_> = text
            .chars()
            .filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c))
            .collect();
        Self(
            words
                .chain(han.windows(2).map(|pair| pair.iter().collect()))
                .collect(),
        )
    }

    pub fn overlap(&self, text: &str) -> f64 {
        if self.0.is_empty() {
            return 0.0;
        }
        self.0.intersection(&Self::new(text).0).count() as f64 / self.0.len() as f64
    }

    /// Fact weights remain constant. Conversation recall decays by at most 40% in one year.
    pub fn score(&self, text: &str, vector: f64, fact: bool, age_seconds: f64) -> (f64, f64, f64) {
        let lexical = self.overlap(text);
        let (boost, recency) = if fact {
            (0.05, 1.0)
        } else {
            let elapsed = age_seconds.max(0.0) / 86400.0;
            (0.0, (1.0 - elapsed / 365.0 * 0.4).max(0.6))
        };
        let raw = ((vector + 0.35 * lexical + boost) * recency).min(1.0);
        (raw, lexical, recency)
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl MemoryQuery {
    #[new]
    fn from_text(text: &Bound<'_, PyString>) -> Self {
        Self::new(&text.to_string_lossy())
    }

    #[pyo3(name = "overlap")]
    fn lexical_overlap(&self, text: &Bound<'_, PyString>) -> f64 {
        self.overlap(&text.to_string_lossy())
    }

    fn rank<'py>(&self, rows: &Bound<'py, PyList>, limit: usize) -> PyResult<Vec<Ranked<'py>>> {
        let mut scored = Vec::with_capacity(rows.len());
        for row in rows {
            let (hit, content, vector, fact, age, id) = row.extract::<(
                Bound<PyDict>,
                Bound<PyString>,
                f64,
                bool,
                f64,
                Bound<PyBytes>,
            )>()?;
            let (raw, lexical, recency) = self.score(&content.to_string_lossy(), vector, fact, age);
            // Match round(raw, 6) before ordering. Scaling by 1e6 would double-round ties.
            let score = format!("{raw:.6}").parse::<f64>()?;
            scored.push((id, (hit, score, vector, lexical, recency)));
        }
        scored.sort_by(|(id_a, a), (id_b, b)| {
            b.1.partial_cmp(&a.1)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| id_a.as_bytes().cmp(id_b.as_bytes()))
        });
        Ok(scored.into_iter().take(limit).map(|(_, hit)| hit).collect())
    }
}

/// Original row indices, end exclusive. Never split a long row across receipts.
#[cfg_attr(feature = "python", pyfunction)]
pub fn table_batches(lengths: Vec<usize>, target: usize) -> Vec<(usize, usize)> {
    let mut batches = Vec::new();
    let (mut first, mut used) = (0, 0usize);
    for (i, length) in lengths.iter().enumerate() {
        let width = length.saturating_add(1);
        if i > first && (used.saturating_add(width) > target || i - first == 80) {
            batches.push((first, i));
            first = i;
            used = 0;
        }
        used = used.saturating_add(width);
    }
    if first < lengths.len() {
        batches.push((first, lengths.len()));
    }
    batches
}
