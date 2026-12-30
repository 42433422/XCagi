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

    /// Binary search only advances its lower bound on a successful probe.
    /// Keep that cost, falling back to the indivisible latest turn.
    pub fn summary_window<E>(
        &self,
        covered: usize,
        keep: usize,
        (budget, required, reserve): (usize, usize, usize),
        mut measure: impl FnMut(usize) -> Result<usize, E>,
    ) -> Result<(usize, usize), E> {
        let mut retained = required;
        let start = self.recent(covered, keep, |index| {
            let cost = measure(index)?;
            let fits = cost.saturating_add(reserve) <= budget;
            if fits {
                retained = cost;
            }
            Ok(fits)
        })?;
        // Leave room for summary framing even when the preferred output cannot fit.
        Ok((
            start,
            reserve.min(budget.saturating_sub(retained).saturating_sub(32)),
        ))
    }

    // A summary cannot consume an unresolved final call, even when all
    // messages fit. A cached summary is separate from the original history.
    pub fn prefix<E>(
        &self,
        length: usize,
        fits: impl FnMut(usize) -> Result<bool, E>,
    ) -> Result<usize, E> {
        self.prefix_from(0, length, fits)
    }

    // Codex compact.rs uses source positions across a history snapshot. Keep
    // the same cut index while the host consumes successive complete batches.
    fn prefix_from<E>(
        &self,
        offset: usize,
        end: usize,
        fits: impl FnMut(usize) -> Result<bool, E>,
    ) -> Result<usize, E> {
        let stop = offset + fitting(end - offset, fits)?;
        let boundary = if stop == end && self.safe.get(end) == Some(&true) {
            end
        } else {
            self.starts[self.starts.partition_point(|&i| i <= stop) - 1]
        };
        Ok(boundary - offset)
    }
}

#[cfg(feature = "python")]
type Rows<'py> = Bound<'py, PyList>;
#[cfg(feature = "python")]
type Pending<'py> = (Rows<'py>, usize, usize, Option<Rows<'py>>);
#[cfg(feature = "python")]
type Window<'py> = (
    Rows<'py>,
    usize,
    usize,
    Bound<'py, PyAny>,
    Option<Pending<'py>>,
);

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
    /// Codex compact.rs assembles a privileged prefix and retained history
    /// from one snapshot. XCAGI summaries can replace only a verified prefix
    /// of this conversation. A pending batch has no authority to update it.
    #[staticmethod]
    fn prepare<'py>(
        messages: &Rows<'py>,
        context: &Bound<'py, PyAny>,
        limits: (usize, i64, usize, usize, bool),
        callbacks: (Bound<'py, PyAny>, Bound<'py, PyAny>, Bound<'py, PyAny>),
        failure: (Bound<'py, PyAny>, Bound<'py, pyo3::types::PyDict>),
    ) -> PyResult<Window<'py>> {
        use crate::context::View;
        use pyo3::intern;
        let (pre, budget, keep, reserve, enabled) = limits;
        let (measure, fingerprint, wrap) = callbacks;
        let (error, diagnostics) = failure;
        let py = messages.py();
        let system = PyList::empty(py);
        let history = PyList::empty(py);
        for row in messages.iter() {
            let role = row.field("role")?;
            if role.eq(intern!(py, "system"))? || role.eq(intern!(py, "developer"))? {
                system.append(row)?;
            } else {
                history.append(row)?;
            }
        }
        let cuts = Self::from_python(&history)?;
        let tail = |i| history.get_slice(i, history.len());
        let assemble = |i| {
            system
                .add(tail(i))?
                .cast_into::<PyList>()
                .map_err(PyErr::from)
        };
        let count = |rows: &Rows<'py>| measure.call1((rows,))?.extract::<usize>();
        let cost = |rows: &Rows<'py>| {
            if rows.eq(messages)? {
                Ok(pre)
            } else {
                count(rows)
            }
        };
        let required = cost(&assemble(cuts.latest())?)?;
        if !messages.is_empty() && (budget < 0 || required > budget as usize) {
            diagnostics.set_item("reason", "fixed_context_overflow")?;
            diagnostics.set_item("required_tokens", required)?;
            diagnostics.set_item("system_tokens", count(&system)?)?;
            diagnostics.set_item("latest_turn_tokens", count(&tail(cuts.latest()))?)?;
            return Err(PyErr::from_value(error.call(
                ("当前模型的输入预算不足以容纳系统指令、工具定义和本轮完整输入。",),
                Some(&diagnostics),
            )?));
        }
        let mut covered = 0;
        let mut summary = intern!(py, "").clone().into_any();
        let mut owner_len = 0;
        if !context.is_none() {
            let owned = context.getattr("conversation_history")?;
            if history.get_slice(0, owned.len()?).eq(&owned)? {
                owner_len = owned.len()?;
                let text = context.getattr("summary")?;
                if text.is_truthy()? {
                    let end = context.getattr("summary_covered_until")?.add(1)?;
                    if end.gt(0)? && end.le(cuts.latest())? {
                        let n = end.extract()?;
                        if cuts.can_resume(n)
                            && context
                                .getattr("summary_fingerprint")?
                                .eq(fingerprint.call1((history.get_slice(0, n),))?)?
                        {
                            covered = n;
                            summary = text;
                        }
                    }
                }
            }
        }
        let rows = assemble(covered)?;
        if covered > 0 {
            rows.insert(system.len(), wrap.call1((&summary,))?)?;
        }
        let post = cost(&rows)?;
        if messages.is_empty() || post <= budget as usize {
            return Ok((rows, post, covered, summary, None));
        }
        let reject = |reason: &str| error.call1((reason,)).map(PyErr::from_value);
        if !enabled {
            return Err(reject("上下文超过预算且压缩已关闭，原文未被裁剪。")?);
        }
        let (start, room) =
            cuts.summary_window(covered, keep, (budget as usize, required, reserve), |i| {
                count(&assemble(i)?)
            })?;
        if start <= covered || room == 0 {
            return Err(reject(
                "上下文无法完整保留最新输入与历史摘要，原文未被裁剪。",
            )?);
        }
        let batch = rows.get_slice(
            system.len(),
            system.len() + (start - covered) + usize::from(covered > 0),
        );
        let prefix = (owner_len >= start).then(|| history.get_slice(0, start));
        Ok((
            assemble(start)?,
            post,
            start,
            summary,
            Some((batch, room, system.len(), prefix)),
        ))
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
    #[pyo3(name = "summary_window")]
    fn py_window(
        &self,
        covered: usize,
        keep: usize,
        limits: (usize, usize, usize),
        measure: &Bound<'_, PyAny>,
    ) -> PyResult<(usize, usize)> {
        self.summary_window(covered, keep, limits, |n| measure.call1((n,))?.extract())
    }
    fn batch(&self, offset: usize, fits: &Bound<'_, PyAny>) -> PyResult<usize> {
        if self.starts.binary_search(&offset).is_err() {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "invalid batch boundary",
            ));
        }
        self.prefix_from(offset, self.safe.len() - 1, |n| {
            fits.call1((n,))?.is_truthy()
        })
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
    assert_eq!(after.prefix_from(4, 5, |n| Ok::<_, ()>(n == 1)), Ok(1));
    assert_eq!(after.prefix_from(4, 5, |_| Ok::<_, ()>(false)), Ok(0));
    assert_eq!(after.recent(0, 1, |_| Ok::<_, ()>(false)), Ok(4));
    let costs = |i| Ok::<_, ()>(500 - 100 * i);
    assert_eq!(
        after.summary_window(0, 5, (160, 100, 64), costs),
        Ok((4, 28))
    );
    assert_eq!(
        after.summary_window(0, 5, (132, 100, 64), costs),
        Ok((4, 0))
    );
}
