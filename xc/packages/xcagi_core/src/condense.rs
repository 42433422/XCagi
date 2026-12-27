//! Whole user turns (Codex history.rs) intersected with OpenHands' safe
//! manipulation indices. Keep unresolved calls paired across user follow-ups.
//! OpenHands SDK 885242b5, MIT. See LICENSE.OpenHands and openhands.json.
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList},
};
use std::collections::HashSet;

#[pyclass(frozen)]
pub struct HistoryCuts {
    starts: Vec<usize>,
    safe: Vec<bool>,
}

// Last passing position in an ordered sequence, preferring one probe when
// the whole prefix fits. The host owns tokenization and model-specific overhead.
fn fitting(mut hi: usize, mut fits: impl FnMut(usize) -> PyResult<bool>) -> PyResult<usize> {
    if hi == 0 || fits(hi)? {
        return Ok(hi);
    }
    let mut lo = 0;
    while lo + 1 < hi {
        let mid = lo + (hi - lo) / 2;
        if fits(mid)? {
            lo = mid;
        } else {
            hi = mid;
        }
    }
    Ok(lo)
}

#[pymethods]
impl HistoryCuts {
    #[new]
    fn new(events: &Bound<'_, PyList>) -> PyResult<Self> {
        let py = events.py();
        let mut pending = HashSet::new();
        let mut starts = vec![0];
        let mut safe = Vec::with_capacity(events.len() + 1);
        safe.push(true);
        for (i, event) in events.iter().enumerate() {
            let row = event.cast::<PyDict>()?;
            let role = dict_field!(row, "role");
            if role.eq(intern!(py, "user"))? {
                if i > 0 && pending.is_empty() {
                    starts.push(i);
                }
            } else if role.eq(intern!(py, "assistant"))? {
                let calls = dict_field!(row, "tool_calls");
                if calls.is_truthy()? {
                    for call in calls.try_iter()? {
                        let id = dict_field!(call?.cast_into::<PyDict>()?, "id");
                        pending.insert(if id.is_truthy()? {
                            id.str()?.to_string()
                        } else {
                            format!("missing-tool-id-{i}")
                        });
                    }
                }
                let legacy = dict_field!(row, "function_call");
                if legacy.is_truthy()? {
                    pending.insert(function_key(legacy.cast()?)?);
                }
            } else if role.eq(intern!(py, "tool"))? {
                let id = dict_field!(row, "tool_call_id");
                if id.is_truthy()? {
                    pending.remove(&id.str()?.to_string());
                }
            } else if role.eq(intern!(py, "function"))? {
                pending.remove(&function_key(row)?);
            }
            safe.push(pending.is_empty());
        }
        Ok(Self { starts, safe })
    }

    #[getter]
    fn latest(&self) -> usize {
        *self.starts.last().unwrap()
    }

    fn can_resume(&self, index: usize) -> bool {
        index > 0 && index <= self.latest() && self.safe[index]
    }

    // Protect at least the newest turn, even if it alone exhausts the budget.
    fn recent(&self, covered: usize, keep: usize, fits: &Bound<'_, PyAny>) -> PyResult<usize> {
        let limit = (self.safe.len() - 1).saturating_sub(keep.max(1));
        let start = self.starts.partition_point(|&i| i <= limit.max(covered)) - 1;
        let last = self.starts.len() - 1;
        let cut = |n: usize| self.starts[last - n].max(covered);
        let n = fitting(last - start, |n| fits.call1((cut(n),))?.is_truthy())?;
        Ok(cut(n))
    }

    // A summary cannot consume an unresolved final call, even when all
    // messages fit. A cached summary is separate from the original history.
    fn prefix(&self, length: usize, fits: &Bound<'_, PyAny>) -> PyResult<usize> {
        let count = fitting(length, |n| fits.call1((n,))?.is_truthy())?;
        if count == length && self.safe.get(length) == Some(&true) {
            return Ok(length);
        }
        Ok(self.starts[self.starts.partition_point(|&i| i <= count) - 1])
    }
}

fn function_key(row: &Bound<'_, PyDict>) -> PyResult<String> {
    let name = row
        .get_item(intern!(row.py(), "name"))?
        .map(|v| v.str().map(|s| s.to_string()))
        .transpose()?
        .unwrap_or_default();
    Ok(format!("function:{name}"))
}
