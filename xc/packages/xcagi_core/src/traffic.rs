//! NeuroBus admission. The host supplies monotonic time and serializes each call.
//! Like Codex utils/cache, use a bounded LRU. Peeking preserves claim order:
//! duplicate reads must never extend a claim's life or move its eviction point.
use indexmap::IndexMap;
use lru::LruCache;
#[cfg(feature = "python")]
use pyo3::{exceptions::PyValueError, prelude::*, PyTraverseError, PyVisit};
use std::collections::{HashMap, VecDeque};
use std::num::NonZeroUsize;

// Match the existing lazy allocation even for very large configured limits.
fn bounded<T>(limit: usize) -> LruCache<String, T> {
    let mut cache = LruCache::unbounded();
    cache.resize(NonZeroUsize::new(limit).unwrap_or(NonZeroUsize::MIN));
    cache
}

struct Claim<T> {
    started: f64,
    owner: String,
    result: Option<T>,
}

pub struct EventClaims<T> {
    entries: LruCache<String, Claim<T>>,
    ttl: f64,
}

impl<T> EventClaims<T> {
    fn expire(&mut self, now: f64) {
        while self
            .entries
            .peek_lru()
            .is_some_and(|(_, claim)| now - claim.started >= self.ttl)
        {
            self.entries.pop_lru();
        }
    }
    pub fn new(ttl: f64, limit: usize) -> Self {
        Self {
            entries: bounded(limit),
            ttl,
        }
    }
    pub fn acquire(&mut self, now: f64, key: &str, owner: &str) -> bool {
        self.expire(now);
        if self.entries.contains(key) {
            return false;
        }
        self.entries.put(
            key.into(),
            Claim {
                started: now,
                owner: owner.into(),
                result: None,
            },
        );
        true
    }
    pub fn contains(&mut self, now: f64, key: &str) -> bool {
        self.expire(now);
        self.entries.contains(key)
    }
    pub fn finish(&mut self, now: f64, key: &str, owner: &str, result: T) {
        self.expire(now);
        if let Some(entry) = self.entries.peek_mut(key).filter(|e| e.owner == owner) {
            entry.result = Some(result);
        }
    }
    pub fn result(&mut self, now: f64, key: &str) -> Option<&T> {
        self.expire(now);
        self.entries.peek(key)?.result.as_ref()
    }
    pub fn remove(&mut self, key: &str, owner: &str) {
        if self.entries.peek(key).is_some_and(|e| e.owner == owner) {
            self.entries.pop(key);
        }
    }
    pub fn counts(&mut self, now: f64) -> (usize, usize) {
        self.expire(now);
        let finished = self
            .entries
            .iter()
            .filter(|(_, e)| e.result.is_some())
            .count();
        (self.entries.len(), finished)
    }
}

#[cfg(feature = "python")]
#[pyclass(name = "EventClaims", module = "xcagi_core")]
struct PyClaims(EventClaims<Py<PyAny>>);

#[cfg(feature = "python")]
#[pymethods]
impl PyClaims {
    #[new]
    fn new(ttl: f64, limit: usize) -> Self {
        Self(EventClaims::new(ttl, limit))
    }
    fn acquire(&mut self, now: f64, key: &str, owner: &str) -> bool {
        self.0.acquire(now, key, owner)
    }
    fn contains(&mut self, now: f64, key: &str) -> bool {
        self.0.contains(now, key)
    }
    fn finish(&mut self, now: f64, key: &str, owner: &str, result: Py<PyAny>) {
        self.0.finish(now, key, owner, result)
    }
    fn result(&mut self, py: Python<'_>, now: f64, key: &str) -> Option<Py<PyAny>> {
        self.0.result(now, key).map(|r| r.clone_ref(py))
    }
    fn remove(&mut self, key: &str, owner: &str) {
        self.0.remove(key, owner)
    }
    fn counts(&mut self, now: f64) -> (usize, usize) {
        self.0.counts(now)
    }
    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        for (_, entry) in self.0.entries.iter() {
            visit.call(&entry.result)?;
        }
        Ok(())
    }
    fn __clear__(&mut self) {
        self.0.entries.clear();
    }
}

/// Sliding windows use epoch seconds for the public reset timestamp.
/// Only admission refreshes key recency. Metric probes never evict users.
#[cfg_attr(feature = "python", pyclass(module = "xcagi_core"))]
pub struct RequestWindows {
    values: LruCache<String, VecDeque<f64>>,
    span: f64,
}
impl RequestWindows {
    pub fn new(span: f64, max_keys: usize) -> Self {
        Self {
            values: bounded(max_keys),
            span,
        }
    }
}
#[cfg_attr(feature = "python", pymethods)]
impl RequestWindows {
    #[cfg(feature = "python")]
    #[new]
    fn py_new(span: f64, max_keys: usize) -> Self {
        Self::new(span, max_keys)
    }
    pub fn sample(
        &mut self,
        now: f64,
        key: &str,
        limit: Option<usize>,
    ) -> (bool, usize, Option<f64>) {
        let queue = if limit.is_some() {
            self.values.get_or_insert_mut_ref(key, VecDeque::new)
        } else if let Some(queue) = self.values.peek_mut(key) {
            queue
        } else {
            return (false, 0, None);
        };
        let cutoff = now - self.span;
        while queue.front().is_some_and(|&t| t <= cutoff) {
            queue.pop_front();
        }
        let admit = limit.is_some_and(|max| queue.len() < max);
        if admit {
            queue.push_back(now);
        }
        let result = (admit, queue.len(), queue.front().map(|t| t + self.span));
        if queue.is_empty() {
            self.values.pop(key);
        }
        result
    }
    pub fn clear(&mut self) {
        self.values.clear();
    }
}

#[derive(Debug, PartialEq, Eq)]
pub struct InvalidLimit(pub &'static str);

#[cfg(feature = "python")]
impl From<InvalidLimit> for PyErr {
    fn from(error: InvalidLimit) -> Self {
        PyValueError::new_err(error.0)
    }
}

pub type Limit = (f64, f64);
pub type Metrics = (f64, f64, f64, u64, u64, f64);
fn validate((capacity, rate): Limit) -> Result<Limit, InvalidLimit> {
    if capacity <= 0. {
        return Err(InvalidLimit("capacity must be positive"));
    }
    if rate <= 0. {
        return Err(InvalidLimit("refill_rate must be positive"));
    }
    Ok((capacity, rate))
}

#[cfg_attr(feature = "python", pyclass(module = "xcagi_core"))]
pub struct Bucket {
    capacity: f64,
    refill_rate: f64,
    tokens: f64,
    last: f64,
    allowed: u64,
    rejected: u64,
    wait: f64,
}

impl Bucket {
    fn full((capacity, refill_rate): Limit, last: f64) -> Self {
        Self {
            capacity,
            refill_rate,
            tokens: capacity,
            last,
            allowed: 0,
            rejected: 0,
            wait: 0.,
        }
    }
    fn update(&mut self, now: f64, (cap, rate): Limit) {
        self.tokens = self.available(now).min(cap);
        self.last = self.last.max(now);
        self.capacity = cap;
        self.refill_rate = rate;
    }
    pub fn new(now: f64, limit: Limit, initial: Option<f64>) -> Result<Self, InvalidLimit> {
        let mut b = Self::full(validate(limit)?, now);
        if let Some(tokens) = initial {
            b.tokens = tokens;
        }
        Ok(b)
    }
}

#[cfg_attr(feature = "python", pymethods)]
impl Bucket {
    #[cfg(feature = "python")]
    #[new]
    fn py_new(now: f64, limit: Limit, initial: Option<f64>) -> PyResult<Self> {
        Ok(Self::new(now, limit, initial)?)
    }
    #[cfg(feature = "python")]
    #[getter]
    fn capacity(&self) -> f64 {
        self.capacity
    }
    #[cfg(feature = "python")]
    #[getter]
    fn refill_rate(&self) -> f64 {
        self.refill_rate
    }
    pub fn available(&self, now: f64) -> f64 {
        if now <= self.last {
            self.tokens
        } else {
            (self.tokens + (now - self.last) * self.refill_rate).min(self.capacity)
        }
    }
    pub fn take(&mut self, now: f64, amount: f64) -> f64 {
        if amount <= 0. {
            return 0.;
        }
        let balance = self.available(now) - amount;
        if balance >= 0. {
            self.tokens = balance;
            self.last = self.last.max(now);
            self.allowed += 1;
            return 0.;
        }
        self.rejected += 1;
        let delay = -balance / self.refill_rate;
        self.wait += delay;
        delay
    }
    pub fn drain(&mut self, now: f64) {
        self.tokens = 0.;
        self.last = now;
    }
    pub fn change(&mut self, now: f64, limit: Limit) -> Result<(), InvalidLimit> {
        self.update(now, validate(limit)?);
        Ok(())
    }
    pub fn metrics(&self, now: f64) -> Metrics {
        (
            self.capacity,
            self.refill_rate,
            self.available(now),
            self.allowed,
            self.rejected,
            self.wait / self.rejected.max(1) as f64,
        )
    }
}

#[derive(Default)]
struct Scope {
    limits: HashMap<String, Limit>,
    active: IndexMap<String, Bucket>,
}
pub type Breakdown = Vec<(String, Metrics)>;
impl Scope {
    fn take(&mut self, now: f64, key: &str, default: Limit) -> f64 {
        if let Some(b) = self.active.get_mut(key) {
            return b.take(now, 1.);
        }
        let limit = self.limits.get(key).copied().unwrap_or(default);
        let mut bucket = Bucket::full(limit, now);
        let wait = bucket.take(now, 1.);
        self.active.insert(key.into(), bucket);
        wait
    }
    fn snapshot(&self, now: f64) -> Breakdown {
        self.active
            .iter()
            .map(|(name, b)| (name.clone(), b.metrics(now)))
            .collect()
    }
}

#[cfg_attr(feature = "python", pyclass(module = "xcagi_core"))]
pub struct EventRates {
    global: Bucket,
    domains: Scope,
    events: Scope,
    allowed: u64,
}

impl EventRates {
    pub fn new(now: f64, limit: Limit) -> Result<Self, InvalidLimit> {
        Ok(Self {
            global: Bucket::full(validate(limit)?, now),
            domains: Scope::default(),
            events: Scope::default(),
            allowed: 0,
        })
    }
    fn scope(&mut self, domain: bool) -> &mut Scope {
        if domain {
            &mut self.domains
        } else {
            &mut self.events
        }
    }
}

#[cfg_attr(feature = "python", pymethods)]
impl EventRates {
    #[cfg(feature = "python")]
    #[new]
    fn py_new(now: f64, limit: Limit) -> PyResult<Self> {
        Ok(Self::new(now, limit)?)
    }
    pub fn change(&mut self, now: f64, limit: Limit) -> Result<(), InvalidLimit> {
        self.global.change(now, limit)
    }
    pub fn configure(
        &mut self,
        now: f64,
        domain: bool,
        key: String,
        limit: Limit,
    ) -> Result<(), InvalidLimit> {
        let scope = self.scope(domain);
        validate(limit)?;
        if let Some(b) = scope.active.get_mut(&key) {
            b.update(now, limit);
        }
        scope.limits.insert(key, limit);
        Ok(())
    }
    pub fn drain(&mut self, now: f64, domain: bool, key: &str) {
        if let Some(b) = self.scope(domain).active.get_mut(key) {
            b.drain(now);
        }
    }
    // Charge in order. A rejected domain still consumed global capacity.
    pub fn admit(&mut self, now: f64, domain: &str, event: &str) -> (u8, f64) {
        let default = (self.global.capacity, self.global.refill_rate);
        let wait = self.global.take(now, 1.);
        if wait > 0. {
            return (1, wait);
        }
        if !domain.is_empty() {
            let wait = self.domains.take(now, domain, default);
            if wait > 0. {
                return (2, wait);
            }
        }
        let wait = self.events.take(now, event, default);
        if wait > 0. {
            return (3, wait);
        }
        self.allowed += 1;
        (0, 0.)
    }
    pub fn snapshot(&self, now: f64) -> (u64, Metrics, Breakdown, Breakdown) {
        (
            self.allowed,
            self.global.metrics(now),
            self.domains.snapshot(now),
            self.events.snapshot(now),
        )
    }
}

// Codex retry eligibility and backoff, retaining separate scheduled vs
// started counters when the host deadline cancels a pending retry.
#[derive(Default)]
#[cfg_attr(feature = "python", pyclass(module = "xcagi_core", subclass, get_all))]
pub struct RetryProgress {
    _attempt: i32,
    _started_attempts: u64,
    retry_exhausted: bool,
    _success: bool,
    _total_delay: f64,
    _actual_backoff_sec: f64,
}

impl RetryProgress {
    pub fn retry_count(&self) -> u64 {
        self._started_attempts.saturating_sub(1)
    }
}

#[cfg_attr(feature = "python", pymethods)]
impl RetryProgress {
    #[cfg(feature = "python")]
    #[new]
    fn new() -> Self {
        Self::default()
    }
    #[cfg(feature = "python")]
    #[getter(retry_count)]
    fn py_count(&self) -> u64 {
        self.retry_count()
    }
    pub fn remaining(&self, limit: i32) -> i64 {
        (i64::from(limit) - i64::from(self._attempt)).max(0) + 1
    }
    pub fn record_attempt(&mut self) {
        self._started_attempts += 1;
        self.retry_exhausted = false;
    }
    pub fn schedule(&mut self, eligible: bool, limit: i32) -> bool {
        self.retry_exhausted = eligible && self._attempt >= limit;
        if !eligible || self.retry_exhausted {
            return false;
        }
        self._attempt += 1;
        true
    }
    pub fn delay(&mut self, base: f64, factor: f64, ceiling: f64, jitter: f64) -> f64 {
        let value = crate::task::backoff(self._attempt - 1, base, factor, ceiling) + jitter;
        self._total_delay += value;
        value
    }
    pub fn record_backoff(&mut self, elapsed: f64) {
        self._actual_backoff_sec += elapsed;
    }
    pub fn record_success(&mut self) {
        self._success = true;
    }
}

#[cfg(feature = "python")]
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RequestWindows>()?;
    m.add_class::<Bucket>()?;
    m.add_class::<EventRates>()?;
    m.add_class::<PyClaims>()?;
    m.add_class::<RetryProgress>()
}

#[test]
fn probes_do_not_refresh_ownership_or_recency() {
    let mut claims = EventClaims::new(5., 2);
    assert!(claims.acquire(0., "a", "first"));
    claims.finish(1., "a", "other", 1);
    assert_eq!(claims.result(1., "a"), None);
    assert!(claims.acquire(5., "a", "next"));
    claims.remove("a", "first");
    claims.finish(6., "a", "next", 2);
    assert_eq!(claims.result(6., "a"), Some(&2));
    let mut windows = RequestWindows::new(5., 2);
    for key in ["a", "b"] {
        assert!(windows.sample(0., key, Some(1)).0);
    }
    assert_eq!(windows.sample(1., "a", None).1, 1);
    windows.sample(2., "c", Some(1));
    assert_eq!(windows.sample(2., "a", None).1, 0);
    assert!(windows.sample(5., "b", Some(1)).0);
}

#[test]
fn rejection_charges_earlier_scopes_but_not_unstarted_retries() {
    let mut rates = EventRates::new(0., (2., 1.)).unwrap();
    rates.configure(0., true, "d".into(), (1., 2.)).unwrap();
    assert_eq!(rates.admit(0., "d", "a"), (0, 0.));
    assert_eq!(rates.admit(0., "d", "a"), (2, 0.5));
    assert_eq!(rates.admit(0., "", "b"), (1, 1.));
    let mut retry = RetryProgress::default();
    retry.record_attempt();
    assert!(retry.schedule(true, 1));
    assert_eq!(retry.retry_count(), 0);
    retry.record_attempt();
    assert!(!retry.schedule(true, 1));
    assert_eq!(retry.retry_count(), 1);
}
