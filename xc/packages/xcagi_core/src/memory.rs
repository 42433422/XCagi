//! MemoryV2 lexical overlap and retrieval ranking. One query serves all active hits.
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyBytes, PyDict, PyList, PyString},
};
use regex::Regex;
use std::collections::HashSet;
use std::sync::LazyLock;

/// Check the newest delivery and its original intent in one reverse scan.
/// Like Codex mark_stage1_job_succeeded, a later acknowledgement cannot
/// grant write authority. Only legacy failures predate the intent record.
pub fn delivery<V: crate::dimensions::RunData>(
    run_id: &V,
    receipt: &V,
    newest: impl Iterator<Item = Result<V, V::Error>>,
) -> Result<bool, V::Error> {
    if !receipt.field("run_id")?.same(run_id)? {
        return Ok(false);
    }
    let mut failed = false;
    for event in newest {
        let event = event?;
        let queued = match event.attr("event_type")?.string() {
            Some("runtime.memory_writeback.queued") => true,
            Some("runtime.memory_writeback") if !failed => false,
            _ => continue,
        };
        let data = event.attr("data")?;
        if !data.is_object() || !event.attr("run_id")?.same(run_id)? {
            return Ok(false);
        }
        let state: &[&str] = if failed {
            &[]
        } else {
            &["memory_status", "conversation_status", "reason"]
        };
        let identity = [
            "run_id",
            "task_id",
            "root_run_id",
            "turn_id",
            "tenant_id",
            "feedback_id",
            "delivery_source_sha256",
            "delivery_scope_sha256",
            "evidence_sha256",
        ];
        for key in identity.into_iter().chain(state.iter().copied()) {
            if !data.field(key)?.same(&receipt.field(key)?)? {
                return Ok(false);
            }
        }
        if queued {
            return Ok(data.field("memory_status")?.equals("queued")?
                && data.field("reason")?.equals("terminal_delivery_queued")?
                && data.marked("delivery_source_sha256")?);
        }
        if !receipt.field("memory_status")?.equals("unavailable")?
            && !receipt
                .field("conversation_status")?
                .equals("unavailable")?
        {
            return Ok(false);
        }
        failed = true;
    }
    Ok(failed && receipt.get("delivery_source_sha256")?.is_none())
}

pub fn task_issue<V: crate::context::Meter>(
    original: &V,
    current: &V,
) -> Result<&'static str, V::Error> {
    let task = original.field("task_id")?;
    let root = original.field("root_run_id")?;
    Ok(if !task.nonblank()? || !root.nonblank()? {
        "source_task_identity_unavailable"
    } else if !current.field("task_id")?.same(&task)?
        || !current.field("root_run_id")?.same(&root)?
    {
        "source_task_identity_changed"
    } else {
        ""
    })
}

#[cfg(feature = "python")]
type Obj<'py> = Bound<'py, PyAny>;
#[cfg(feature = "python")]
#[pyfunction]
pub fn memory_delivery<'py>(
    run_id: &Obj<'py>,
    receipt: &Obj<'py>,
    newest: &Obj<'py>,
) -> PyResult<bool> {
    delivery(run_id, receipt, newest.try_iter()?)
}
#[cfg(feature = "python")]
#[pyfunction]
pub fn memory_task_issue<'py>(original: &Obj<'py>, current: &Obj<'py>) -> PyResult<&'static str> {
    task_issue(original, current)
}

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

/// Group transitions in encounter order, including legacy composite intent names.
#[cfg_attr(feature = "python", pyfunction)]
pub fn memory_transitions(intents: Vec<String>) -> Vec<(Vec<String>, f64, usize)> {
    let mut counts = indexmap::IndexMap::new();
    for pair in intents.windows(2) {
        *counts.entry(pair.join("->")).or_insert(0usize) += 1;
    }
    counts
        .into_iter()
        .filter(|(_, n)| *n >= 2)
        .map(|(key, n)| {
            (
                key.split("->").map(str::to_owned).collect(),
                (n as f64 * 0.15).min(0.95),
                n,
            )
        })
        .collect()
}

/// Reassignment must debit first, even when both intents coincide at a clamp.
pub fn adjust_patterns<E>(
    recognized: &str,
    corrected: Option<&str>,
    feedback: &str,
    legacy: bool,
    mut apply: impl FnMut(&str, f64) -> Result<(), E>,
) -> Result<(), E> {
    match (feedback, corrected.filter(|s| !s.is_empty())) {
        ("confirmed", _) => apply(recognized, 0.1),
        ("negated", _) => apply(recognized, -0.15),
        ("corrected", Some(target)) if legacy => apply(target, -0.1),
        ("corrected", Some(target)) => {
            apply(recognized, -0.1)?;
            apply(target, 0.1)
        }
        _ => apply(recognized, 0.0),
    }
}

#[cfg(feature = "python")]
#[pyfunction(signature=(actions, recognized, corrected, feedback, legacy))]
pub fn memory_adjust_patterns(
    actions: &Bound<'_, PyList>,
    recognized: &str,
    corrected: Option<&str>,
    feedback: &str,
    legacy: bool,
) -> PyResult<()> {
    adjust_patterns(recognized, corrected, feedback, legacy, |intent, delta| {
        for row in actions {
            let action = row.cast::<PyDict>()?;
            if dict_field!(action, "intent").eq(intent)? {
                let key = pyo3::intern!(actions.py(), "confidence");
                let score = action
                    .get_item(key)?
                    .map(|v| v.extract::<f64>())
                    .transpose()?
                    .unwrap_or(0.5);
                action.set_item(
                    key,
                    if score.is_nan() {
                        0.99
                    } else {
                        (score + delta).clamp(0.1, 0.99)
                    },
                )?;
            }
        }
        Ok(())
    })
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn memory_slot_similarity(
    left: &Bound<'_, PyDict>,
    right: &Bound<'_, PyDict>,
) -> PyResult<f64> {
    if left.is_empty() && right.is_empty() {
        return Ok(1.0);
    }
    let (mut matched, mut common) = (0, 0);
    let py = left.py();
    for key in [
        intern!(py, "unit_name"),
        intern!(py, "spec"),
        intern!(py, "model_number"),
        intern!(py, "quantity"),
        intern!(py, "product_name"),
    ] {
        if let (Some(a), Some(b)) = (left.get_item(key)?, right.get_item(key)?) {
            if a.is_truthy()? && b.is_truthy()? {
                common += 1;
                matched += i32::from(a.str()?.as_any().eq(b.str()?)?);
            }
        }
    }
    Ok(if common == 0 {
        0.5
    } else {
        matched as f64 / common as f64
    })
}

/// Pattern identity excludes changing quantities and specs. Match the persisted
/// 64-bit prefix and slot order so a migration cannot split a user's history.
#[cfg(feature = "python")]
#[pyfunction]
pub fn memory_pattern_key(intent: &str, slots: &Bound<'_, PyDict>) -> PyResult<String> {
    use sha2::{Digest, Sha256};
    let mut hash = Sha256::new();
    hash.update(intent.as_bytes());
    for name in ["unit_name", "product_name", "model_number"] {
        if let Some(value) = slots.get_item(name)? {
            if value.is_truthy()? {
                hash.update(b"|");
                hash.update(name.as_bytes());
                hash.update(b"=");
                let text = value.call_method1(intern!(slots.py(), "__format__"), ("",))?;
                hash.update(text.cast::<PyString>()?.to_str()?.as_bytes());
            }
        }
    }
    let prefix: [u8; 8] = hash.finalize()[..8]
        .try_into()
        .expect("SHA256 has 32 bytes");
    Ok(format!("{:016x}", u64::from_be_bytes(prefix)))
}

/// Preserve the first maximum and defer confidence access until it is relevant.
#[cfg(feature = "python")]
#[pyfunction]
pub fn memory_best_pattern<'py>(
    actions: &Bound<'py, PyList>,
    intent: &Bound<'py, PyAny>,
    slots: &Bound<'py, PyDict>,
    threshold: f64,
    similarity: Option<&Bound<'py, PyAny>>,
) -> PyResult<Option<(Bound<'py, PyDict>, f64)>> {
    let mut best = None;
    let mut high = 0.0;
    for row in actions {
        let action = row.cast_into::<PyDict>()?;
        if dict_field!(&action, "intent").ne(intent)? {
            continue;
        }
        let prior = action
            .get_item(intern!(actions.py(), "slots"))?
            .unwrap_or_else(|| PyDict::new(actions.py()).into_any());
        let mut score: f64 = match similarity {
            Some(custom) => custom.call1((slots, prior))?.extract()?,
            None => memory_slot_similarity(slots, prior.cast::<PyDict>()?)?,
        };
        if score < 0.5 {
            score *= action
                .get_item("confidence")?
                .map(|v| v.extract::<f64>())
                .transpose()?
                .unwrap_or(0.5);
        }
        if score > high && score >= threshold {
            high = score;
            best = Some((action, high));
        }
    }
    Ok(best)
}
