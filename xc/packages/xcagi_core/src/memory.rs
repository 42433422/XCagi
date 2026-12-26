//! Existing MemoryV2 lexical overlap. One query serves all active hits.
#[cfg(feature = "python")]
use pyo3::prelude::*;
use std::collections::HashSet;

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
}

#[cfg(feature = "python")]
#[pymethods]
impl MemoryQuery {
    #[new]
    fn from_text(text: &Bound<'_, pyo3::types::PyString>) -> Self {
        Self::new(&text.to_string_lossy())
    }

    #[pyo3(name = "overlap")]
    fn lexical_overlap(&self, text: &Bound<'_, pyo3::types::PyString>) -> f64 {
        self.overlap(&text.to_string_lossy())
    }
}
