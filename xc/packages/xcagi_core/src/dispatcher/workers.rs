//! Adapt Codex AgentRegistry spawn capacity and generation-specific release.
//! XCAGI also retains displaced workers until completion. Only the latest
//! SQL claim is eligible for renewal. No host callbacks perform SQL here.
use indexmap::IndexMap;

type Claim = (String, String, u64);
pub struct Slots<H> {
    current: IndexMap<String, (String, u64, H)>,
    draining: IndexMap<Claim, H>,
    restart: bool,
}

impl<H> Default for Slots<H> {
    fn default() -> Self {
        Self {
            current: IndexMap::new(),
            draining: IndexMap::new(),
            restart: false,
        }
    }
}

impl<H> Slots<H> {
    // The host holds the coordinator lock for each transition. Draining
    // includes displaced generations, even though only current claims renew.
    pub fn request_start(&mut self, live: bool, stopped: bool) -> &'static str {
        self.restart = live && stopped;
        match (live, stopped) {
            (false, _) => "start",
            (true, true) => "wake",
            (true, false) => "running",
        }
    }
    pub fn request_stop(&mut self) {
        self.restart = false;
    }
    fn drained(&self, stopped: bool) -> bool {
        stopped && self.occupied() == 0
    }
    pub fn after_drain(&mut self, stopped: bool) -> Option<bool> {
        self.drained(stopped)
            .then(|| std::mem::take(&mut self.restart))
    }
    pub fn occupied(&self) -> usize {
        self.current.len() + self.draining.len()
    }
    pub fn workers(&self) -> impl Iterator<Item = &H> {
        self.current
            .values()
            .map(|(_, _, h)| h)
            .chain(self.draining.values())
    }
    pub fn publish<E>(
        &mut self,
        claim: Claim,
        handle: H,
        limit: usize,
        alive: impl FnOnce(&H) -> Result<bool, E>,
    ) -> Result<bool, E> {
        if self.draining.contains_key(&claim) {
            return Ok(false);
        }
        let (run, owner, generation) = claim;
        let prior = self.current.get(&run);
        let retain = match prior {
            Some((prev, seq, _)) if (prev, *seq) == (&owner, generation) => return Ok(false),
            Some((_, _, old)) => alive(old)?,
            None => false,
        };
        if self.occupied() - usize::from(prior.is_some() && !retain) >= limit {
            return Ok(false);
        }
        let replaced = self
            .current
            .insert(run.clone(), (owner, generation, handle));
        if let Some((prev, seq, old)) = replaced.filter(|_| retain) {
            self.draining.insert((run, prev, seq), old);
        }
        Ok(true)
    }
    pub fn release(&mut self, claim: Claim) {
        if self.draining.shift_remove(&claim).is_some() {
            return;
        }
        let (run, owner, generation) = claim;
        if matches!(self.current.get(&run), Some((id, n, _)) if id == &owner && *n == generation) {
            self.current.shift_remove(&run);
        }
    }
    pub fn due<E>(
        &mut self,
        now: f64,
        mut alive: impl FnMut(&H) -> Result<bool, E>,
        deadline: impl Fn(&H) -> Result<f64, E>,
    ) -> Result<Vec<(&str, &H)>, E> {
        // Collect indices first: an unavailable host must not partially drain
        // the set or cause a still-live worker to lose its reservation.
        let split = self.draining.len();
        let current = self.current.values().map(|(_, _, h)| h);
        let mut done = Vec::new();
        for (i, h) in self.draining.values().chain(current).enumerate() {
            if !alive(h)? {
                done.push(i)
            }
        }
        for i in done.into_iter().rev() {
            if i < split {
                self.draining.shift_remove_index(i);
            } else {
                self.current.shift_remove_index(i - split);
            }
        }
        let mut due = Vec::new();
        for (id, (_, _, h)) in &self.current {
            if deadline(h)? <= now {
                due.push((id.as_str(), h))
            }
        }
        Ok(due)
    }
}

// Codex backfill keeps the original boundary across interrupted passes.
// Each XCAGI handoff also has its own SQL witness. Unbounded LRU is an
// ordered map here: a failed preflight moves to the back, never evicts.
#[cfg_attr(feature = "python", pyclass)]
pub struct DeferredHandoffs {
    cutoff: Option<String>,
    pending: lru::LruCache<String, String>,
}

#[cfg(feature = "python")]
use pyo3::{pyclass, pymethods};

#[cfg_attr(feature = "python", pymethods)]
impl DeferredHandoffs {
    #[cfg(feature = "python")]
    #[new]
    fn new() -> Self {
        Self::default()
    }
    pub fn __bool__(&self) -> bool {
        self.cutoff.is_some() || !self.pending.is_empty()
    }
    #[cfg(feature = "python")]
    #[getter]
    fn cutoff(&self) -> Option<&str> {
        self.cutoff.as_deref()
    }
    pub fn retry_startup(&mut self, cutoff: String) {
        self.cutoff.get_or_insert(cutoff);
    }
    pub fn remember(&mut self, rows: Vec<(String, String)>, cutoff: Option<&str>) {
        if cutoff.is_some() {
            if self.cutoff.as_deref() != cutoff {
                return;
            }
            self.cutoff = None;
        }
        for (id, witness) in rows {
            match self.pending.peek_mut(&id) {
                None => {
                    self.pending.put(id, witness);
                }
                Some(old) if cutoff.is_none() => *old = witness,
                _ => {}
            }
        }
    }
    pub fn batch(&self) -> Vec<(String, String)> {
        self.pending
            .iter()
            .rev()
            .take(8)
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect()
    }
    pub fn rotate(&mut self, id: &str, witness: &str) -> bool {
        self.pending.peek(id).is_some_and(|w| w == witness) && self.pending.promote(id)
    }
    pub fn settle(&mut self, id: &str, witness: &str) {
        if self.pending.peek(id).is_some_and(|w| w == witness) {
            self.pending.pop(id);
        }
    }
}

impl Default for DeferredHandoffs {
    fn default() -> Self {
        Self {
            cutoff: None,
            pending: lru::LruCache::unbounded(),
        }
    }
}

#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::dispatcher::{
        coordinator::{self, Admission},
        renewal_delay,
    };
    use pyo3::{
        exceptions::PyKeyError, intern, prelude::*, types::PyDict, PyTraverseError, PyVisit,
    };
    type Handle = Py<PyAny>;
    #[pyclass]
    #[derive(Default)]
    pub(crate) struct WorkerSlots(Slots<Handle>);
    fn alive(py: Python<'_>, h: &Handle) -> PyResult<bool> {
        h.bind(py)
            .getattr(intern!(py, "thread"))?
            .call_method0(intern!(py, "is_alive"))?
            .is_truthy()
    }
    fn deadline(py: Python<'_>, h: &Handle) -> PyResult<f64> {
        h.bind(py)
            .getattr(intern!(py, "next_heartbeat_at"))?
            .extract()
    }
    impl WorkerSlots {
        pub(crate) fn decide(
            &self,
            py: Python<'_>,
            stopped: bool,
            limit: usize,
            admitted: usize,
            now: f64,
        ) -> PyResult<Admission> {
            coordinator::admission(stopped, self.occupied(), limit, admitted, || {
                Ok(self.earliest(py)?.is_some_and(|t| t <= now))
            })
        }
    }
    #[pymethods]
    impl WorkerSlots {
        #[new]
        fn new() -> Self {
            Self::default()
        }
        fn request_start(&mut self, live: bool, stopped: bool) -> &'static str {
            self.0.request_start(live, stopped)
        }
        fn request_stop(&mut self) {
            self.0.request_stop()
        }
        pub(crate) fn after_drain(&mut self, stopped: bool) -> Option<bool> {
            self.0.after_drain(stopped)
        }
        fn occupied(&self) -> usize {
            self.0.occupied()
        }
        fn workers(&self, py: Python<'_>) -> Vec<Handle> {
            self.0.workers().map(|x| x.clone_ref(py)).collect()
        }
        pub(crate) fn register(
            &mut self,
            py: Python<'_>,
            claim: Claim,
            worker: Handle,
            limit: usize,
        ) -> PyResult<bool> {
            self.0.publish(claim, worker, limit, |h| alive(py, h))
        }
        pub(crate) fn release(&mut self, claim: Claim) {
            self.0.release(claim)
        }
        fn __getitem__(&self, py: Python<'_>, run: &str) -> PyResult<Handle> {
            self.0
                .current
                .get(run)
                .map(|v| v.2.clone_ref(py))
                .ok_or_else(|| PyKeyError::new_err(run.to_owned()))
        }
        #[getter]
        fn retired<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
            let rows = PyDict::new(py);
            for (key, h) in &self.0.draining {
                rows.set_item(key.clone(), h)?
            }
            Ok(rows)
        }
        fn earliest(&self, py: Python<'_>) -> PyResult<Option<f64>> {
            let mut due = None;
            for (_, _, h) in self.0.current.values() {
                let t = deadline(py, h)?;
                if due.is_none_or(|d| t < d) {
                    due = Some(t)
                }
            }
            Ok(due)
        }
        // Codex waits for all memberships. Only current SQL claims wake for renewal.
        pub(crate) fn wait_delay(
            &self,
            py: Python<'_>,
            stopped: bool,
            poll: f64,
            failed: bool,
            now: f64,
        ) -> PyResult<Option<f64>> {
            let remaining = self.earliest(py)?.map(|due| due - now);
            Ok((!self.0.drained(stopped)).then(|| renewal_delay(poll, failed, remaining)))
        }
        // Bound launches even when a worker releases its slot inline.
        // Renew earlier claims before paying for another SQL preflight.
        fn admission(
            &self,
            py: Python<'_>,
            stopped: bool,
            limit: usize,
            admitted: usize,
            now: f64,
        ) -> PyResult<&'static str> {
            Ok(match self.decide(py, stopped, limit, admitted, now)? {
                Admission::Wait => "wait",
                Admission::Wake => "wake",
                Admission::Renew => "renew",
                Admission::Claim => "claim",
            })
        }
        fn due(&mut self, py: Python<'_>, now: f64) -> PyResult<Vec<(String, Handle)>> {
            Ok(self
                .0
                .due(now, |h| alive(py, h), |h| deadline(py, h))?
                .into_iter()
                .map(|(id, h)| (id.to_owned(), h.clone_ref(py)))
                .collect())
        }
        // As in Codex heartbeat_global_phase2_job, use the published owner,
        // never mutable task metadata. Drop the lock and borrow across SQL.
        fn renew(
            slf: &Bound<'_, Self>,
            lock: &Bound<'_, PyAny>,
            clock: &Bound<'_, PyAny>,
            heartbeat: &Bound<'_, PyAny>,
            interval: f64,
        ) -> PyResult<()> {
            use coordinator::host::locked;
            let py = slf.py();
            let now = || clock.call0()?.extract::<f64>();
            let started = now()?;
            let claims = locked(lock, || {
                let mut slots = slf.try_borrow_mut()?;
                let due = slots.due(py, started)?;
                Ok(due
                    .into_iter()
                    .map(|(run, worker)| {
                        let (owner, count, _) = &slots.0.current[&run];
                        ((run, owner.clone(), *count), worker)
                    })
                    .collect::<Vec<_>>())
            })?;
            for (claim, worker) in claims {
                let started = now()?;
                let success = heartbeat.call1(&claim)?.is_truthy()?;
                let retry = if success { None } else { Some(now()?) };
                locked(lock, || {
                    slf.try_borrow()?.heartbeat(
                        py,
                        &claim.0,
                        worker.bind(py),
                        started,
                        interval,
                        retry,
                    )
                })?;
            }
            Ok(())
        }
        fn heartbeat(
            &self,
            py: Python<'_>,
            run: &str,
            item: &Bound<'_, PyAny>,
            started: f64,
            interval: f64,
            retry: Option<f64>,
        ) -> PyResult<()> {
            if self
                .0
                .current
                .get(run)
                .is_some_and(|v| v.2.bind(py).is(item))
            {
                let due = retry.map_or(started + interval, |now| now + (interval / 2.).min(1.));
                item.setattr(intern!(py, "next_heartbeat_at"), due)?;
            }
            Ok(())
        }
        fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
            for h in self.0.workers() {
                visit.call(h)?
            }
            Ok(())
        }
        fn __clear__(&mut self) {
            self.0 = Slots::default()
        }
    }
}
#[cfg(feature = "python")]
pub(crate) use host::WorkerSlots;

#[test]
fn displaced_threads_count_but_never_renew() {
    let mut slots = Slots::default();
    let key = |g| ("a".into(), "same-owner".into(), g);
    let live = |_: &u8| Ok::<_, ()>(true);
    assert!(slots.publish(key(1), 1, 2, live).unwrap());
    assert!(slots.publish(key(2), 2, 2, live).unwrap());
    assert!(!slots.publish(key(3), 3, 2, live).unwrap());
    assert_eq!(slots.occupied(), 2);
    assert_eq!(slots.due(1., live, |_| Ok(1.)).unwrap(), vec![("a", &2)]);
    assert_eq!(slots.request_start(true, true), "wake");
    assert_eq!(slots.after_drain(true), None);
    slots.release(key(1));
    slots.release(key(1));
    assert_eq!(slots.workers().copied().collect::<Vec<_>>(), [2]);
    slots.release(key(2));
    assert_eq!(slots.occupied(), 0);
    assert_eq!(slots.after_drain(true), Some(true));
    assert_eq!(slots.after_drain(true), Some(false));
}
