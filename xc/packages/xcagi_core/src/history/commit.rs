//! Codex thread_history::handle_rollout_items_with_changes coalesces an ordered
//! batch. Here only the locked prefix is durable. A plan replacement retains
//! the original audits but can omit other events from that prefix.
const AUDIT: &str = "run.state_changed";

#[derive(Default)]
pub struct Commit {
    pub audits: usize,
    pub cause: Option<usize>,
    pub saved: usize,
    pub incoming: usize,
    pub advanced: bool,
}

impl Commit {
    /// One-based ordinal in the published history, after filtering. Delivery
    /// and observation events never cause the transition they describe.
    pub fn observe(
        &mut self,
        kind: &str,
        fresh: bool,
        saved: bool,
        incoming: bool,
        ordinal: usize,
    ) {
        if saved {
            self.saved = ordinal;
        }
        if incoming {
            self.incoming = ordinal;
            self.advanced = fresh;
        }
        if fresh
            && !matches!(
                kind,
                AUDIT | "run.observed" | "runtime.memory_writeback.queued"
            )
        {
            self.cause = Some(ordinal - 1);
        }
    }

    pub fn checkpoint(&self) -> (bool, Option<usize>) {
        (
            self.saved > self.incoming,
            self.advanced.then_some(self.incoming),
        )
    }
}

#[cfg(feature = "python")]
pub(crate) mod python {
    use super::*;
    use crate::{context::View, memory_graph::object};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet},
    };
    type Event<'py> = Bound<'py, PyAny>;

    pub(crate) const PROTOCOL: &str = "agent-loop-observation.v1";
    pub(crate) const KEY: &str = "_loop_observation";

    fn stamp(events: &Bound<'_, PyList>, event: &Event<'_>, ordinal: usize) -> PyResult<()> {
        let py = events.py();
        let parent = if ordinal > 1 {
            events
                .get_item(ordinal - 2)?
                .getattr(intern!(py, "event_id"))?
        } else {
            intern!(py, "").clone().into_any()
        };
        event.getattr(intern!(py, "data"))?.set_item(
            KEY,
            object!(py;
            protocol:PROTOCOL, sequence:ordinal, previous_event_id:parent),
        )
    }

    #[pyfunction(signature=(run,event,*,index=None))]
    pub(crate) fn stamp_event(
        run: &Event<'_>,
        event: &Event<'_>,
        index: Option<usize>,
    ) -> PyResult<()> {
        let events = run.getattr("events")?.cast_into::<PyList>()?;
        stamp(
            &events,
            event,
            index
                .unwrap_or(events.len())
                .checked_add(1)
                .ok_or_else(|| pyo3::exceptions::PyIndexError::new_err("invalid event index"))?,
        )
    }

    type Projection<'py> = (usize, Option<Event<'py>>, bool, Option<usize>);

    #[pyfunction]
    pub(crate) fn commit_history<'py>(
        run: &Event<'py>,
        previous: &Event<'py>,
        merged: bool,
        saved: &Event<'py>,
        incoming: &Event<'py>,
        deepcopy: &Event<'py>,
    ) -> PyResult<Projection<'py>> {
        let py = run.py();
        let rows = run.getattr("events")?.cast_into::<PyList>()?;
        let mut batch = Commit::default();
        let id = intern!(py, "event_id");
        let kind = intern!(py, "event_type");
        let prior = PySet::empty(py)?;
        let audits = PyDict::new(py);
        let mut prefix = 0;
        if !previous.is_none() {
            let previous = previous.getattr("events")?.cast_into::<PyList>()?;
            if merged {
                // merge_run_events has already restored and copied these rows.
                prefix = previous.len();
            } else {
                for row in previous {
                    let key = row.getattr(id)?;
                    prior.add(&key)?;
                    if row.getattr(kind)?.eq(AUDIT)? {
                        audits.set_item(key, row)?;
                    }
                }
                batch.audits = audits.len();
            }
        }
        let result = rows.get_slice(0, prefix);
        let track = saved.is_truthy()? || incoming.is_truthy()?;
        if !audits.is_empty() {
            let seen = PySet::empty(py)?;
            for row in rows.iter() {
                seen.add(row.getattr(id)?)?;
            }
            for (key, row) in audits.iter() {
                if !seen.contains(key)? {
                    result.append(deepcopy.call1((row,))?)?;
                }
            }
        }
        for (index, row) in result.iter().enumerate() {
            if merged {
                batch.audits += usize::from(row.getattr(kind)?.eq(AUDIT)?);
            }
            if track {
                let key = row.getattr(id)?;
                batch.observe(AUDIT, false, key.eq(saved)?, key.eq(incoming)?, index + 1);
            }
        }
        for index in prefix..rows.len() {
            let row = rows.get_item(index)?;
            let key = row.getattr(id)?;
            if let Some(locked) = audits.get_item(&key)? {
                if track {
                    batch.observe(
                        AUDIT,
                        false,
                        key.eq(saved)?,
                        key.eq(incoming)?,
                        result.len() + 1,
                    );
                }
                result.append(deepcopy.call1((locked,))?)?;
                continue;
            }
            let tag = row.getattr(kind)?;
            if tag.eq(AUDIT)? && !row.getattr("sequence")?.is_truthy()? {
                continue;
            }
            let fresh = merged || !prior.contains(&key)?;
            let ordinal = result.len() + 1;
            if fresh
                && row
                    .getattr(intern!(py, "data"))?
                    .field(KEY)?
                    .field("protocol")?
                    .eq(PROTOCOL)?
            {
                stamp(&result, &row, ordinal)?;
            }
            batch.observe(
                tag.extract::<&str>().unwrap_or("other"),
                fresh,
                track && key.eq(saved)?,
                track && key.eq(incoming)?,
                ordinal,
            );
            result.append(row)?;
        }
        run.setattr("events", &result)?;
        let (restore, count) = batch.checkpoint();
        Ok((
            batch.audits + 1,
            batch.cause.map(|i| result.get_item(i)).transpose()?,
            restore,
            count,
        ))
    }
}

#[test]
fn delivery_is_not_a_cause_and_late_checkpoints_never_rewind() {
    let mut batch = Commit::default();
    batch.observe("run.started", false, false, true, 1);
    batch.observe("run.failed", true, true, false, 2);
    batch.observe("runtime.memory_writeback.queued", true, false, false, 3);
    batch.observe(AUDIT, true, false, false, 4);
    assert_eq!(batch.cause, Some(1));
    assert_eq!(batch.checkpoint(), (true, None));
    batch.observe("run.observed", true, false, true, 5);
    assert_eq!(batch.cause, Some(1));
    assert_eq!(batch.checkpoint(), (false, Some(5)));
}
