use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PySet},
    PyTraverseError, PyVisit,
};

/// Codex ToolSearchHandler resolves registered entries before exposure. Match
/// the first exact pair before filtering, even when a component contains dots.
/// The host still reauthorizes each ranked batch against live Mod policy.
#[pyfunction]
pub(super) fn tool_search_candidates<'py>(
    registry: &Bound<'py, PyDict>,
    exact: &Bound<'py, PyAny>,
    allowed: &Bound<'py, PyAny>,
    inline: &Bound<'py, PyAny>,
    preferred: &Bound<'py, PyAny>,
    score: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PyDict>, Bound<'py, PyDict>)> {
    let py = registry.py();
    let join = intern!(py, ".").getattr(intern!(py, "join"))?;
    let mut entries = Vec::with_capacity(registry.len());
    for (key, spec) in registry {
        let id = join.call1((&key,))?;
        if !exact.is_none() && id.eq(exact)? {
            entries = vec![(id, key, spec)];
            break;
        }
        entries.push((id, key, spec));
    }
    let candidates = PyDict::new(py);
    // Preserve exact-match precedence. No registry callbacks run until
    // the snapshot is complete, even if one later mutates the registry.
    let mut ranked = Vec::with_capacity(entries.len());
    for (id, key, spec) in entries {
        if (!allowed.is_none() && !allowed.contains(&id)?)
            || (!inline.is_none() && !inline.call1((&spec,))?.is_truthy()?)
        {
            continue;
        }
        if score.is_none() {
            candidates.set_item(key, spec)?;
        } else {
            ranked.push((id, key, spec));
        }
    }
    if score.is_none() {
        return Ok((candidates, PyDict::new(py)));
    }
    let rows = PyList::new(py, ranked.iter().map(|(id, _, spec)| (id, spec)))?;
    let scores = score.call1((&rows, false))?.cast_into::<PyDict>()?;
    if !inline.is_none() {
        // Prior user context can only restore an unmatched, host-approved read.
        let prior = score.call1((&rows, true))?;
        for (key, weight) in prior.cast::<PyDict>()? {
            let current = scores.get_item(&key)?;
            if weight.gt(0)? && !current.map(|v| v.is_truthy()).transpose()?.unwrap_or(false) {
                scores.set_item(key, 1)?;
            }
        }
    }
    for (id, key, spec) in ranked {
        let weight = scores.get_item(&id)?;
        let matched = weight.map(|w| w.gt(0)).transpose()?.unwrap_or(false);
        if matched || preferred.contains(id)? {
            candidates.set_item(key, spec)?;
        }
    }
    Ok((candidates, scores))
}

/// Rank the current projection using the same tie-breaks as employee discovery.
/// Keep the original pair objects and borrow the score tables, including on a
/// narrowly authorized batch drawn from a much larger catalog.
#[pyfunction]
pub(super) fn tool_search_keys<'py>(
    items: &Bound<'py, PyDict>,
    scores: &Bound<'py, PyDict>,
    history: &Bound<'py, PyDict>,
    preferred: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    PyList::new(items.py(), ranked_keys(items, scores, history, preferred)?)
}

fn ranked_keys<'py>(
    items: &Bound<'py, PyDict>,
    scores: &Bound<'py, PyDict>,
    history: &Bound<'py, PyDict>,
    preferred: &Bound<'py, PyAny>,
) -> PyResult<Vec<Py<PyAny>>> {
    let py = items.py();
    let keys: Vec<_> = items.iter().map(|(key, _)| key).collect();
    let join = intern!(py, ".").getattr(intern!(py, "join"))?;
    let mut ranked = Vec::with_capacity(keys.len());
    for (i, key) in keys.iter().enumerate() {
        let (tool, action): (&str, &str) = key.extract()?;
        let id = if action.is_empty() {
            key.get_item(0)?
        } else {
            join.call1((key,))?
        };
        let score = scores
            .get_item(&id)?
            .map(|v| v.extract())
            .transpose()?
            .unwrap_or(0);
        let rate = history.get_item(&id)?.map(|v| v.extract()).transpose()?;
        let rank = crate::discovery::priority(preferred.contains(&id)?, score, rate);
        ranked.push((rank, tool, action, i));
    }
    ranked.sort_unstable();
    Ok(ranked
        .into_iter()
        .map(|(_, _, _, i)| keys[i].clone().unbind())
        .collect())
}

// Codex tool_search.rs::search_code_mode counts only policy-approved definitions.
// Keep live authorization lazy: callers may stop iterating after one page, and
// an employee's Mod grants can change before the next page is requested.
#[pyclass(module = "xcagi_core")]
struct SearchPages {
    keys: std::vec::IntoIter<Py<PyAny>>,
    pending: Option<(Py<PyDict>, Py<PyAny>)>,
    width: usize,
    remaining: usize,
}

#[pymethods]
impl SearchPages {
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__<'py>(&mut self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some((items, authorize)) = self.pending.take() else {
            return Ok(None);
        };
        while self.remaining != 0 && self.keys.len() != 0 {
            let batch = PyDict::new(py);
            for key in self.keys.by_ref().take(self.width) {
                batch.set_item(&key, items.bind(py).as_any().get_item(&key)?)?;
            }
            let visible = authorize.bind(py).call1((&batch,))?.cast_into::<PyDict>()?;
            let page = PyList::empty(py);
            for (key, _) in &batch {
                if let Some(spec) = visible.get_item(key)? {
                    page.append(spec)?;
                    self.remaining -= 1;
                    if self.remaining == 0 {
                        break;
                    }
                }
            }
            if !page.is_empty() {
                if self.remaining > 0 && self.keys.len() > 0 {
                    self.pending = Some((items, authorize));
                }
                return Ok(Some(page));
            }
        }
        Ok(None)
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        if let Some((items, authorize)) = &self.pending {
            visit.call(items)?;
            visit.call(authorize)?;
        }
        for key in self.keys.as_slice() {
            visit.call(key)?;
        }
        Ok(())
    }
    fn __clear__(&mut self) {
        self.pending = None;
        self.keys = Vec::new().into_iter();
    }
}

#[pyfunction]
pub(super) fn tool_search_pages<'py>(
    candidates: Option<Bound<'py, PyDict>>,
    scores: &Bound<'py, PyDict>,
    preferred: &Bound<'py, PyAny>,
    limit: &Bound<'py, PyAny>,
    history: &Bound<'py, PyAny>,
    authorize: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = scores.py();
    let rates = if history.is_none() {
        PyDict::new(py)
    } else {
        let matched = PySet::empty(py)?;
        for (name, score) in scores {
            if score.gt(0)? {
                matched.add(name)?;
            }
        }
        history.call1((matched,))?.cast_into::<PyDict>()?
    };
    if !limit.is_none() && limit.le(0)? {
        return Ok(PyList::empty(py).try_iter()?.into_any());
    }
    if let Some(items) = candidates.as_ref().filter(|_| !limit.is_none()) {
        let keys = ranked_keys(items, scores, &rates, preferred)?;
        let width = if limit.ge(keys.len())? {
            keys.len()
        } else {
            limit.extract()?
        };
        let pages = SearchPages {
            keys: keys.into_iter(),
            pending: Some((items.clone().unbind(), authorize.clone().unbind())),
            width,
            remaining: width,
        };
        return Ok(Bound::new(py, pages)?.into_any());
    }
    // Unrestricted catalog enumeration must restore session tools before ranking.
    let visible = authorize.call1((candidates,))?.cast_into::<PyDict>()?;
    let page = PyList::empty(py);
    for key in ranked_keys(&visible, scores, &rates, preferred)? {
        page.append(visible.as_any().get_item(key)?)?;
        if !limit.is_none() && limit.le(page.len())? {
            break;
        }
    }
    Ok(PyList::new(py, [page])?.try_iter()?.into_any())
}
