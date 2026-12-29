//! Codex core/src/context_manager/history.rs charges the visible context.
//! XCAGI counts Han characters and ASCII words, and retains session order.
use std::collections::HashSet;

type Terms = HashSet<String>;

#[derive(Default)]
struct Cost {
    han: usize,
    words: usize,
    continued: bool,
}

impl Cost {
    // Only tokenize for selection. Plain estimation needs no per-word allocations.
    fn scan(&mut self, text: &str, mut terms: Option<&mut Terms>) {
        let mut start = 0;
        for (i, c) in text
            .char_indices()
            .chain(std::iter::once((text.len(), '\0')))
        {
            if c.is_ascii_alphabetic() {
                continue;
            }
            if i > start {
                self.words += usize::from(start != 0 || !self.continued);
                if let Some(set) = terms.as_mut().filter(|_| i - start >= 2) {
                    set.insert(text[start..i].to_ascii_lowercase());
                }
            }
            if ('\u{4e00}'..='\u{9fff}').contains(&c) {
                self.han += 1;
                if let Some(set) = terms.as_mut() {
                    set.insert(c.to_string());
                }
            }
            start = i + c.len_utf8();
        }
        self.continued = text.as_bytes().last().is_some_and(u8::is_ascii_alphabetic);
    }

    fn tokens(&self) -> usize {
        (self.han as f64 * 1.5 + self.words as f64 * 1.3) as usize
    }
}

pub fn estimate(text: &str) -> usize {
    let mut cost = Cost::default();
    cost.scan(text, None);
    cost.tokens()
}

pub fn terms(text: &str) -> Terms {
    let mut result = Terms::new();
    Cost::default().scan(text, Some(&mut result));
    result
}

pub fn jaccard(a: &Terms, b: &Terms) -> f64 {
    let overlap = a.intersection(b).count();
    overlap as f64 / (a.len() + b.len() - overlap).max(1) as f64
}

pub fn score(query: &Terms, text: &str, prior: f64, age: usize) -> (f64, usize) {
    let mut words = Terms::new();
    let mut cost = Cost::default();
    cost.scan(text, (!query.is_empty()).then_some(&mut words));
    let mut relevance = jaccard(query, &words);
    if prior > 0.0 {
        relevance = 0.5 * relevance + 0.5 * prior;
    }
    (
        relevance * 0.7 + 0.85_f64.powf(age as f64) * 0.3,
        cost.tokens(),
    )
}

#[cfg(feature = "python")]
use pyo3::{
    exceptions::{PyIndexError, PyOverflowError, PyTypeError, PyValueError},
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyList, PySlice, PyString},
};

#[cfg(feature = "python")]
#[pyfunction]
fn estimate_tokens(text: &Bound<'_, PyAny>) -> PyResult<usize> {
    if !text.is_truthy()? {
        return Ok(0);
    }
    scan_text(text.cast::<PyString>()?, false).map(|(tokens, _)| tokens)
}

// Preserve the language estimate across slices without retaining a second
// full UTF-8 buffer. Wire bodies, unlike display text, require valid UTF-8.
#[cfg(feature = "python")]
fn scan_text(value: &Bound<'_, PyString>, wire: bool) -> PyResult<(usize, usize)> {
    let n = value.len()?;
    let mut cost = Cost::default();
    let mut bytes = 0;
    let mut scan = |part: &Bound<'_, PyString>| -> PyResult<()> {
        let text = if wire {
            part.to_str()?.into()
        } else {
            part.to_string_lossy()
        };
        bytes += text.len();
        cost.scan(&text, None);
        Ok(())
    };
    if n <= 2048 || value.call_method0("isascii")?.is_truthy()? {
        scan(value)?;
    } else {
        for start in (0..n as isize).step_by(2048) {
            let part = value.get_item(PySlice::new(value.py(), start, start + 2048, 1))?;
            scan(part.cast::<PyString>()?)?;
        }
    }
    Ok((cost.tokens(), bytes))
}

// Adapted from Codex utils/string/src/truncate.rs. The byte floor applies
// to the full request, including serialized arguments and framing.
#[cfg(any(feature = "python", test))]
fn wire_floor(bytes: usize) -> usize {
    bytes.div_ceil(4)
}

#[cfg(feature = "python")]
#[pyfunction(signature = (text, messages=None, approximate=0))]
fn context_tokens(
    text: &Bound<'_, PyString>,
    messages: Option<&Bound<'_, PyAny>>,
    approximate: usize,
) -> PyResult<usize> {
    if let Some(rows) = messages {
        let bytes = text.to_str()?.len();
        let content = estimate_messages_tokens(rows)?;
        let framing = rows.len()?.saturating_mul(4).saturating_add(3);
        return Ok(approximate
            .max(content)
            .max(wire_floor(bytes))
            .saturating_add(framing));
    }
    let (content, bytes) = scan_text(text, true)?;
    Ok(content.max(wire_floor(bytes)))
}

#[cfg(feature = "python")]
#[pyfunction]
fn estimate_messages_tokens(messages: &Bound<'_, PyAny>) -> PyResult<usize> {
    if !messages.is_truthy()? {
        return Ok(0);
    }
    let mut total = 0;
    for msg in messages.try_iter()? {
        let msg = msg?;
        if let Ok(row) = msg.cast::<PyDict>() {
            if let Some(content) = row.get_item("content")?.filter(|s| !s.is_none()) {
                total += estimate_tokens(content.str()?.as_any())?;
            }
        }
    }
    Ok(total)
}

#[cfg(feature = "python")]
#[pyfunction]
fn attention_terms(text: &Bound<'_, PyAny>) -> PyResult<Terms> {
    if !text.is_truthy()? {
        return Ok(Terms::new());
    }
    Ok(terms(&text.cast::<PyString>()?.to_string_lossy()))
}

#[cfg(feature = "python")]
#[pyfunction]
fn attention_jaccard(a: Terms, b: Terms) -> f64 {
    jaccard(&a, &b)
}

#[cfg(feature = "python")]
#[pyfunction]
fn select_attention<'py>(
    query: &Bound<'py, PyAny>,
    items: &Bound<'py, PyList>,
    budget: f64,
    limit: f64,
) -> PyResult<(Vec<Bound<'py, PyAny>>, usize)> {
    let py = items.py();
    let query = attention_terms(query)?;
    let n = items.len();
    let mut ranked = Vec::with_capacity(n);
    for (index, item) in items.iter().enumerate() {
        let value = item.getattr(intern!(py, "content"))?;
        let text = if value.is_truthy()? {
            value.cast::<PyString>()?.to_string_lossy()
        } else {
            "".into()
        };
        let prior = if item.getattr(intern!(py, "source"))?.eq("long_term")? {
            item.getattr(intern!(py, "score"))?.extract()?
        } else {
            0.0
        };
        let (weight, cost) = score(&query, &text, prior, n - 1 - index);
        ranked.push((weight, index, cost, item));
    }
    ranked.sort_by(|a, b| b.0.total_cmp(&a.0));
    let mut selected = Vec::new();
    let mut used = 0;
    for (weight, index, cost, item) in ranked {
        if selected.len() as f64 >= limit {
            break;
        }
        if (used + cost) as f64 > budget {
            continue;
        }
        item.setattr(intern!(py, "score"), weight)?;
        selected.push((index, item));
        used += cost;
    }
    // Equal or aliased memories sort by first occurrence after score updates.
    for (index, item) in &mut selected {
        *index = items.index(&*item)?;
    }
    selected.sort_by_key(|row| row.0);
    Ok((selected.into_iter().map(|(_, item)| item).collect(), used))
}

#[cfg(feature = "python")]
type Text<'py> = Bound<'py, PyString>;

#[cfg(feature = "python")]
#[pyfunction]
fn session_memory<'py>(rows: &Bound<'py, PyAny>) -> PyResult<Vec<(Text<'py>, Text<'py>)>> {
    let py = rows.py();
    let mut recent = std::collections::VecDeque::with_capacity(8);
    for row in rows.try_iter()? {
        let row = row?;
        let read = |idx, fallback: &str| -> PyResult<_> {
            let value = row.get_item(idx)?;
            if value.is_truthy()? {
                value.str()
            } else {
                Ok(PyString::new(py, fallback))
            }
        };
        let fields = read(3, "user").and_then(|role| Ok((role, read(4, "")?)));
        let (role, content) = match fields {
            Ok(pair) => pair,
            Err(e)
                if e.is_instance_of::<PyIndexError>(py) || e.is_instance_of::<PyTypeError>(py) =>
            {
                continue
            }
            Err(e) => return Err(e),
        };
        if !content.is_empty()? {
            if recent.len() == 8 {
                recent.pop_front();
            }
            recent.push_back((role, content));
        }
    }
    Ok(recent.into())
}

#[cfg(feature = "python")]
#[pyfunction]
fn recall_memories<'py>(
    hits: &Bound<'py, PyAny>,
) -> PyResult<Vec<(Text<'py>, f64, Bound<'py, PyAny>)>> {
    let py = hits.py();
    let mut out = Vec::new();
    for hit in hits.try_iter()? {
        let hit = hit?;
        let Ok(row) = hit.cast::<PyDict>() else {
            continue;
        };
        let none = || py.None().into_bound(py);
        let get = |key: &str| -> PyResult<_> { Ok(row.get_item(key)?.unwrap_or_else(none)) };
        let mut content = get("content")?;
        if !content.is_truthy()? {
            content = get("text")?;
        }
        if !content.is_truthy()? {
            continue;
        }
        let content = content.str()?;
        if content.is_empty()? {
            continue;
        }
        let score = if let Some(raw) = row.get_item("score")? {
            if raw.is_instance_of::<PyBool>() {
                continue;
            }
            match py.get_type::<PyFloat>().call1((raw,)) {
                Ok(value) => value.extract::<f64>()?,
                Err(e)
                    if e.is_instance_of::<PyTypeError>(py)
                        || e.is_instance_of::<PyValueError>(py)
                        || e.is_instance_of::<PyOverflowError>(py) =>
                {
                    continue
                }
                Err(e) => return Err(e),
            }
        } else {
            0.0
        };
        if score.is_finite() {
            out.push((content, score, get("metadata")?));
        }
    }
    Ok(out)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(context_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(estimate_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(estimate_messages_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(attention_terms, m)?)?;
    m.add_function(wrap_pyfunction!(attention_jaccard, m)?)?;
    m.add_function(wrap_pyfunction!(select_attention, m)?)?;
    m.add_function(wrap_pyfunction!(session_memory, m)?)?;
    m.add_function(wrap_pyfunction!(recall_memories, m)?)
}

#[test]
fn mixed_language_cost_and_terms() {
    assert_eq!([0, 1, 4, 5].map(wire_floor), [0, 1, 1, 2]);
    assert_eq!(estimate("企A业abc123Th"), 6);
    assert_eq!(terms("A中go.Go!").len(), 2);
    assert_eq!(jaccard(&terms("同GO"), &terms("同go")), 1.0);
    assert_eq!(score(&Terms::new(), "", 0.0, 0), (0.3, 0));
}
