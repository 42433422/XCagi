//! NeuroBus admission. The host supplies monotonic time and serializes each call.
//! Like Codex utils/cache, use a bounded LRU. Peeking preserves claim order:
//! duplicate reads must never extend a claim's life or move its eviction point.
use indexmap::IndexMap;
use lru::LruCache;
use pyo3::{exceptions::PyValueError, prelude::*, PyTraverseError, PyVisit};
use std::collections::{HashMap, VecDeque};

struct Claim {
    started: f64,
    owner: String,
    result: Option<Py<PyAny>>,
}

#[pyclass(module = "xcagi_core")]
struct EventClaims {
    entries: LruCache<String, Claim>,
    ttl: f64,
    limit: usize,
}

impl EventClaims {
    fn expire(&mut self, now: f64) {
        while self
            .entries
            .peek_lru()
            .is_some_and(|(_, claim)| now - claim.started >= self.ttl)
        {
            self.entries.pop_lru();
        }
    }
}

#[pymethods]
impl EventClaims {
    #[new]
    fn new(ttl: f64, limit: usize) -> Self {
        Self {
            entries: LruCache::unbounded(),
            ttl,
            limit: limit.max(1),
        }
    }
    fn acquire(&mut self, now: f64, key: &str, owner: &str) -> bool {
        self.expire(now);
        if self.entries.contains(key) {
            return false;
        }
        if self.entries.len() == self.limit {
            self.entries.pop_lru();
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
    fn contains(&mut self, now: f64, key: &str) -> bool {
        self.expire(now);
        self.entries.contains(key)
    }
    fn finish(&mut self, now: f64, key: &str, owner: &str, result: Py<PyAny>) {
        self.expire(now);
        if let Some(entry) = self.entries.peek_mut(key).filter(|e| e.owner == owner) {
            entry.result = Some(result);
        }
    }
    fn result(&mut self, py: Python<'_>, now: f64, key: &str) -> Option<Py<PyAny>> {
        self.expire(now);
        self.entries
            .peek(key)?
            .result
            .as_ref()
            .map(|r| r.clone_ref(py))
    }
    fn remove(&mut self, key: &str, owner: &str) {
        if self.entries.peek(key).is_some_and(|e| e.owner == owner) {
            self.entries.pop(key);
        }
    }
    fn counts(&mut self, now: f64) -> (usize, usize) {
        self.expire(now);
        (
            self.entries.len(),
            self.entries
                .iter()
                .filter(|(_, e)| e.result.is_some())
                .count(),
        )
    }
    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        for (_, entry) in self.entries.iter() {
            visit.call(&entry.result)?;
        }
        Ok(())
    }
    fn __clear__(&mut self) {
        self.entries.clear();
    }
}

/// Sliding windows use epoch seconds for the public reset timestamp.
/// Only admission refreshes key recency. Metric probes never evict users.
#[pyclass(module = "xcagi_core")]
struct RequestWindows {
    values: LruCache<String, VecDeque<f64>>,
    span: f64,
    max_keys: usize,
}
#[pymethods]
impl RequestWindows {
    #[new]
    fn new(span: f64, max_keys: usize) -> Self {
        Self {
            values: LruCache::unbounded(),
            span,
            max_keys: max_keys.max(1),
        }
    }
    fn sample(&mut self, now: f64, key: &str, limit: Option<usize>) -> (bool, usize, Option<f64>) {
        if limit.is_some() && !self.values.contains(key) {
            if self.values.len() == self.max_keys {
                self.values.pop_lru();
            }
            self.values.put(key.to_owned(), VecDeque::new());
        }
        let slot = if limit.is_some() {
            self.values.get_mut(key)
        } else {
            self.values.peek_mut(key)
        };
        let Some(queue) = slot else {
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
    fn clear(&mut self) {
        self.values.clear();
    }
}

type Limit = (f64, f64);
type Metrics = (f64, f64, f64, u64, u64, f64);
fn validate((capacity, rate): Limit) -> PyResult<Limit> {
    if capacity <= 0. {
        return Err(PyValueError::new_err("capacity must be positive"));
    }
    if rate <= 0. {
        return Err(PyValueError::new_err("refill_rate must be positive"));
    }
    Ok((capacity, rate))
}

#[pyclass(module = "xcagi_core")]
struct Bucket {
    #[pyo3(get)]
    capacity: f64,
    #[pyo3(get)]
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
}

#[pymethods]
impl Bucket {
    #[new]
    fn new(now: f64, limit: Limit, initial: Option<f64>) -> PyResult<Self> {
        let mut b = Self::full(validate(limit)?, now);
        if let Some(tokens) = initial {
            b.tokens = tokens;
        }
        Ok(b)
    }
    fn available(&self, now: f64) -> f64 {
        if now <= self.last {
            self.tokens
        } else {
            (self.tokens + (now - self.last) * self.refill_rate).min(self.capacity)
        }
    }
    fn take(&mut self, now: f64, amount: f64) -> f64 {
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
    fn drain(&mut self, now: f64) {
        self.tokens = 0.;
        self.last = now;
    }
    fn change(&mut self, now: f64, limit: Limit) -> PyResult<()> {
        self.update(now, validate(limit)?);
        Ok(())
    }
    fn metrics(&self, now: f64) -> Metrics {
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
type Breakdown = Vec<(String, Metrics)>;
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

#[pyclass(module = "xcagi_core")]
struct EventRates {
    global: Bucket,
    domains: Scope,
    events: Scope,
    allowed: u64,
}

#[pymethods]
impl EventRates {
    #[new]
    fn new(now: f64, limit: Limit) -> PyResult<Self> {
        Ok(Self {
            global: Bucket::full(validate(limit)?, now),
            domains: Scope::default(),
            events: Scope::default(),
            allowed: 0,
        })
    }
    fn change(&mut self, now: f64, limit: Limit) -> PyResult<()> {
        self.global.change(now, limit)
    }
    fn configure(&mut self, now: f64, domain: bool, key: String, limit: Limit) -> PyResult<()> {
        let scope = if domain {
            &mut self.domains
        } else {
            &mut self.events
        };
        validate(limit)?;
        if let Some(b) = scope.active.get_mut(&key) {
            b.update(now, limit);
        }
        scope.limits.insert(key, limit);
        Ok(())
    }
    fn drain(&mut self, now: f64, domain: bool, key: &str) {
        let scope = if domain {
            &mut self.domains
        } else {
            &mut self.events
        };
        if let Some(b) = scope.active.get_mut(key) {
            b.drain(now);
        }
    }
    // Charge in order. A rejected domain still consumed global capacity.
    fn admit(&mut self, now: f64, domain: &str, event: &str) -> (u8, f64) {
        let default = (self.global.capacity, self.global.refill_rate);
        let mut wait = self.global.take(now, 1.);
        if wait > 0. {
            return (1, wait);
        }
        if !domain.is_empty() {
            wait = self.domains.take(now, domain, default);
            if wait > 0. {
                return (2, wait);
            }
        }
        wait = self.events.take(now, event, default);
        if wait > 0. {
            return (3, wait);
        }
        self.allowed += 1;
        (0, 0.)
    }
    fn snapshot(&self, now: f64) -> (u64, Metrics, Breakdown, Breakdown) {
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
#[pyclass(module = "xcagi_core", subclass, get_all)]
struct RetryProgress {
    _attempt: i32,
    _started_attempts: u64,
    retry_exhausted: bool,
    _success: bool,
    _total_delay: f64,
    _actual_backoff_sec: f64,
}

#[pymethods]
impl RetryProgress {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    #[getter]
    fn retry_count(&self) -> u64 {
        self._started_attempts.saturating_sub(1)
    }
    fn remaining(&self, limit: i32) -> i64 {
        (i64::from(limit) - i64::from(self._attempt)).max(0) + 1
    }
    fn record_attempt(&mut self) {
        self._started_attempts += 1;
        self.retry_exhausted = false;
    }
    fn schedule(&mut self, eligible: bool, limit: i32) -> bool {
        self.retry_exhausted = eligible && self._attempt >= limit;
        if !eligible || self.retry_exhausted {
            return false;
        }
        self._attempt += 1;
        true
    }
    fn delay(&mut self, base: f64, factor: f64, ceiling: f64, jitter: f64) -> f64 {
        let value = crate::task::backoff(self._attempt - 1, base, factor, ceiling) + jitter;
        self._total_delay += value;
        value
    }
    fn record_backoff(&mut self, elapsed: f64) {
        self._actual_backoff_sec += elapsed;
    }
    fn record_success(&mut self) {
        self._success = true;
    }
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RequestWindows>()?;
    m.add_class::<Bucket>()?;
    m.add_class::<EventRates>()?;
    m.add_class::<EventClaims>()?;
    m.add_class::<RetryProgress>()
}
