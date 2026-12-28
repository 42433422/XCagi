//! Whole user turns (Codex history.rs) intersected with OpenHands' safe
//! manipulation indices. Keep unresolved calls paired across user follow-ups.
//! OpenHands SDK 885242b5, MIT. See LICENSE.OpenHands and openhands.json.
use crate::plan::Record;
#[cfg(feature = "python")]
use pyo3::{prelude::*, types::PyList};
use serde_json::Value;
use std::collections::HashSet;

#[cfg_attr(feature = "python", pyclass(frozen))]
pub struct HistoryCuts {
    starts: Vec<usize>,
    safe: Vec<bool>,
}

// Last passing position in an ordered sequence, preferring one probe when
// the whole prefix fits. The host owns tokenization and model-specific overhead.
fn fitting<E>(mut hi: usize, mut fits: impl FnMut(usize) -> Result<bool, E>) -> Result<usize, E> {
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

impl HistoryCuts {
    /// Reject malformed message or call records instead of splitting through them.
    pub fn new(events: &[Value]) -> Option<Self> {
        Self::scan(
            events.iter(),
            |v| Ok(v.as_array().map(|a| a.iter().map(Ok))),
            |v| Ok(v.as_str().map_or_else(|| v.to_string(), str::to_owned)),
        )
        .unwrap()
    }

    fn scan<V: Record, I: Iterator<Item = Result<V, V::Error>>>(
        events: impl ExactSizeIterator<Item = V>,
        calls: impl Fn(V) -> Result<Option<I>, V::Error>,
        text: impl Fn(V) -> Result<String, V::Error>,
    ) -> Result<Option<Self>, V::Error> {
        let populated = |row: &V, key| match row.get(key)? {
            Some(value) if value.truthy()? => Ok::<_, V::Error>(Some(value)),
            _ => Ok(None),
        };
        let function_key = |row: &V| {
            let name = row.get("name")?.map(&text).transpose()?.unwrap_or_default();
            Ok::<_, V::Error>(format!("function:{name}"))
        };
        let mut pending = HashSet::new();
        let mut starts = vec![0];
        let mut safe = Vec::with_capacity(events.len() + 1);
        safe.push(true);
        for (i, row) in events.enumerate() {
            let role = row.field("role")?;
            // A present field already proves object shape on both views.
            if role.is_null() && !row.dictionary()? {
                return Ok(None);
            }
            if role.equals("user")? {
                if i > 0 && pending.is_empty() {
                    starts.push(i);
                }
            } else if role.equals("assistant")? {
                if let Some(tools) = populated(&row, "tool_calls")? {
                    let Some(calls) = calls(tools)? else {
                        return Ok(None);
                    };
                    for call in calls {
                        let call = call?;
                        let id = call.field("id")?;
                        if id.is_null() && !call.dictionary()? {
                            return Ok(None);
                        }
                        pending.insert(if id.truthy()? {
                            text(id)?
                        } else {
                            format!("missing-tool-id-{i}")
                        });
                    }
                }
                if let Some(legacy) = populated(&row, "function_call")? {
                    if !legacy.dictionary()? {
                        return Ok(None);
                    }
                    pending.insert(function_key(&legacy)?);
                }
            } else if role.equals("tool")? {
                if let Some(id) = populated(&row, "tool_call_id")? {
                    pending.remove(&text(id)?);
                }
            } else if role.equals("function")? {
                pending.remove(&function_key(&row)?);
            }
            safe.push(pending.is_empty());
        }
        Ok(Some(Self { starts, safe }))
    }
    pub fn latest(&self) -> usize {
        *self.starts.last().unwrap()
    }

    pub fn can_resume(&self, index: usize) -> bool {
        index > 0 && index <= self.latest() && self.safe[index]
    }

    // Protect at least the newest turn, even if it alone exhausts the budget.
    pub fn recent<E>(
        &self,
        covered: usize,
        keep: usize,
        mut fits: impl FnMut(usize) -> Result<bool, E>,
    ) -> Result<usize, E> {
        let limit = (self.safe.len() - 1).saturating_sub(keep.max(1));
        let start = self.starts.partition_point(|&i| i <= limit.max(covered)) - 1;
        let last = self.starts.len() - 1;
        let cut = |n: usize| self.starts[last - n].max(covered);
        let n = fitting(last - start, |n| fits(cut(n)))?;
        Ok(cut(n))
    }

    // A summary cannot consume an unresolved final call, even when all
    // messages fit. A cached summary is separate from the original history.
    pub fn prefix<E>(
        &self,
        length: usize,
        fits: impl FnMut(usize) -> Result<bool, E>,
    ) -> Result<usize, E> {
        let count = fitting(length, fits)?;
        if count == length && self.safe.get(length) == Some(&true) {
            return Ok(length);
        }
        Ok(self.starts[self.starts.partition_point(|&i| i <= count) - 1])
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl HistoryCuts {
    #[new]
    fn from_python(events: &Bound<'_, PyList>) -> PyResult<Self> {
        Self::scan(
            events.iter(),
            |v| v.try_iter().map(Some),
            |v| Ok(v.str()?.to_string()),
        )?
        .ok_or_else(|| pyo3::exceptions::PyTypeError::new_err("invalid history"))
    }
    #[getter(latest)]
    fn py_latest(&self) -> usize {
        self.latest()
    }
    #[pyo3(name = "can_resume")]
    fn py_can_resume(&self, index: usize) -> bool {
        self.can_resume(index)
    }
    #[pyo3(name = "recent")]
    fn py_recent(&self, covered: usize, keep: usize, fits: &Bound<'_, PyAny>) -> PyResult<usize> {
        self.recent(covered, keep, |n| fits.call1((n,))?.is_truthy())
    }
    #[pyo3(name = "prefix")]
    fn py_prefix(&self, length: usize, fits: &Bound<'_, PyAny>) -> PyResult<usize> {
        self.prefix(length, |n| fits.call1((n,))?.is_truthy())
    }
}

#[test]
fn tool_pair_survives_followup() {
    use serde_json::json;
    let user = json!({"role":"user"});
    let mut messages = vec![
        user.clone(),
        json!({"role":"assistant","tool_calls":[{"id":"id"}]}),
        user.clone(),
    ];
    let before = HistoryCuts::new(&messages).unwrap();
    assert_eq!(before.prefix(3, |_| Ok::<_, ()>(true)), Ok(0));
    messages.extend([json!({"role":"tool","tool_call_id":"id"}), user]);
    let after = HistoryCuts::new(&messages).unwrap();
    assert!(after.can_resume(4) && !after.can_resume(2));
    assert_eq!(after.recent(0, 1, |_| Ok::<_, ()>(false)), Ok(4));
}
