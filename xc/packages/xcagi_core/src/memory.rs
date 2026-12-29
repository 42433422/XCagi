//! MemoryV2 lexical overlap and retrieval ranking. One query serves all active hits.
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyBytes, PyDict, PyList, PyString},
};
use regex::Regex;
use std::collections::HashSet;
use std::sync::LazyLock;

pub enum Observation {
    Missing,
    Existing { corrected: bool },
    Malformed,
}

/// Historical keys remain reserved. Never resurrect an owner's deleted or
/// corrected observation just because the active key has changed.
pub fn observation_revision<V: crate::context::View>(
    row: &V,
    key: &V,
) -> Result<Observation, V::Error> {
    let mut matched = row.field("key")?.same(key)?;
    let history = row.field("history")?;
    if !row.is_object() || !(history.is_null() || history.is_list()) {
        return Ok(Observation::Malformed);
    }
    for event in history.list().into_iter().flatten() {
        let prior = event.field("previous")?;
        if !event.is_object() || !(prior.is_null() || prior.is_object()) {
            return Ok(Observation::Malformed);
        }
        if prior.field("key")?.same(key)? {
            matched = true;
            if !prior
                .field("fingerprint")?
                .same(&row.field("fingerprint")?)?
            {
                return Ok(Observation::Existing { corrected: true });
            }
        }
    }
    Ok(if matched {
        Observation::Existing { corrected: false }
    } else {
        Observation::Missing
    })
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn prior_observation<'py>(
    rows: &Bound<'py, PyAny>,
    key: &Bound<'py, PyAny>,
) -> PyResult<(Option<Bound<'py, PyAny>>, bool)> {
    for row in rows.try_iter()? {
        let row = row?;
        match observation_revision(&row, key)? {
            Observation::Missing => continue,
            Observation::Existing { corrected } => return Ok((Some(row), corrected)),
            Observation::Malformed => {
                return Err(pyo3::exceptions::PyValueError::new_err(
                    "invalid memory history",
                ))
            }
        }
    }
    Ok((None, false))
}

// The vector index uses pairs; direct recall also accepts single Han characters.
fn with_han(text: &str, words: impl Iterator<Item = String>, singles: bool) -> HashSet<String> {
    let mut tokens: HashSet<_> = words.collect();
    let mut last = None;
    for c in text
        .chars()
        .filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c))
    {
        if singles {
            tokens.insert(c.to_string());
        }
        if let Some(prev) = last {
            tokens.insert([prev, c].iter().collect());
        }
        last = Some(c);
    }
    tokens
}

fn lexical_tokens(text: &str) -> HashSet<String> {
    static TOKEN: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[a-z0-9][a-z0-9_.-]{1,30}").unwrap());
    with_han(
        text,
        TOKEN.find_iter(text).map(|m| m.as_str().to_owned()),
        true,
    )
}

// Preserve distinct unpaired surrogates in historical snapshots. Only the
// ASCII/Han tokenizer can safely use lossy decoding, never substring matching.
#[cfg(feature = "python")]
use pyo3::pybacked::PyBackedBytes as Text;
#[cfg(not(feature = "python"))]
type Text = Vec<u8>;

fn compact(text: &[u8]) -> std::borrow::Cow<'_, [u8]> {
    static SPACE: LazyLock<regex::bytes::Regex> =
        LazyLock::new(|| regex::bytes::Regex::new(r"[\s\x1c-\x1f]+").unwrap());
    SPACE.replace_all(text, &b""[..])
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn relation_score(steps: usize) -> f64 {
    if steps == 0 {
        0.0
    } else {
        0.68 / (steps as f64).sqrt()
    }
}

/// Inputs use the host Unicode casefold. Missing strength denotes review or direct recall.
#[cfg_attr(feature = "python", pyfunction)]
pub fn rank_recall(query: &[u8], rows: Vec<(Text, usize, Option<f64>)>) -> Vec<(f64, usize)> {
    let tokens = lexical_tokens(&String::from_utf8_lossy(query));
    let key = compact(query);
    let mut ranked = Vec::new();
    for (i, (text, steps, strength)) in rows.into_iter().enumerate() {
        let score = if !key.is_empty() && memchr::memmem::find(&compact(&text), &key).is_some() {
            1.0
        } else if tokens.is_empty() {
            0.0
        } else {
            let terms = lexical_tokens(&String::from_utf8_lossy(&text));
            let n = terms.intersection(&tokens).count() as f64;
            n / tokens.len() as f64 * 0.78 + n / terms.len().max(1) as f64 * 0.22
        };
        if score > 0.0 || steps != 0 {
            let lexical = match strength {
                Some(weight) if score > 0.0 => score * 0.72 + weight * 0.28,
                _ => score,
            };
            ranked.push((lexical.max(relation_score(steps)).min(1.0), i));
        }
    }
    ranked.sort_by(|a, b| b.0.total_cmp(&a.0));
    ranked
}

fn identifiers(text: &[u8]) -> impl Iterator<Item = String> + '_ {
    static WORD: LazyLock<regex::bytes::Regex> =
        LazyLock::new(|| regex::bytes::Regex::new(r"(?i-u)[a-z0-9]+(?:[._-][a-z0-9]+)*").unwrap());
    // The host supplies at most 8002 code points. The final two distinguish
    // punctuation from continuation, and must never count toward a match.
    let end = text
        .iter()
        .enumerate()
        .filter(|(_, b)| **b & 0xc0 != 0x80)
        .nth(8000)
        .map_or(text.len(), |(i, _)| i);
    WORD.find_iter(text)
        .take_while(move |m| m.end() <= end)
        .map(|m| String::from_utf8_lossy(m.as_bytes()).to_ascii_lowercase())
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn exact_identifiers(query: &[u8]) -> HashSet<String> {
    identifiers(query)
        .filter(|w| {
            w.len() <= 64
                && w.bytes().any(|b| b.is_ascii_alphabetic())
                && w.bytes()
                    .any(|b| b.is_ascii_digit() || matches!(b, b'.' | b'_'))
        })
        .take(8)
        .collect()
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn exact_matches(terms: HashSet<String>, texts: Vec<Text>) -> Vec<usize> {
    texts
        .iter()
        .enumerate()
        .filter(|(_, text)| identifiers(text).any(|w| terms.contains(&w)))
        .map(|(i, _)| i)
        .collect()
}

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
        Self(with_han(text, words, false))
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
