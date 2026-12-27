//! NeuroBus tracks health across requests. Codex RetryOn only gates retries
//! within a single request, so retries do not substitute for this circuit.
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyDict, PyTuple},
};
use std::collections::VecDeque;

type Counts = [u64; 5];
type Stats = (u64, u64, u64, u64, u64, u64, f64, f64);

/// Keep a running sum so sampling never has to scan the window.
#[cfg_attr(feature = "python", pyclass(module = "xcagi_core"))]
pub struct BreakerWindow {
    span: f64,
    width: f64,
    capacity: usize,
    buckets: VecDeque<(f64, Counts)>,
    totals: Counts,
}
impl BreakerWindow {
    pub fn new(span: f64, width: f64, capacity: usize) -> Self {
        Self {
            span,
            width,
            capacity: capacity.max(1),
            buckets: VecDeque::new(),
            totals: [0; 5],
        }
    }
    fn evict(&mut self) {
        if let Some((_, counts)) = self.buckets.pop_front() {
            for (total, expired) in self.totals.iter_mut().zip(counts) {
                *total -= expired;
            }
        }
    }
    fn expire(&mut self, now: f64) {
        while self.buckets.front().is_some_and(|b| b.0 < now - self.span) {
            self.evict();
        }
    }
}

#[cfg_attr(feature = "python", pymethods)]
impl BreakerWindow {
    #[cfg(feature = "python")]
    #[new]
    fn py_new(span: f64, width: f64, capacity: usize) -> Self {
        Self::new(span, width, capacity)
    }
    pub fn reset(&mut self) {
        self.buckets.clear();
        self.totals = [0; 5];
    }
    pub fn snapshot(&self) -> Vec<(f64, Counts)> {
        self.buckets.iter().copied().collect()
    }
    pub fn record(&mut self, now: f64, index: usize) {
        if index >= self.totals.len() {
            return;
        }
        let start = (now / self.width).trunc() * self.width;
        self.expire(now);
        if self.buckets.back().is_none_or(|b| b.0 != start) {
            if self.buckets.len() == self.capacity {
                self.evict();
            }
            self.buckets.push_back((start, [0; 5]));
        }
        if let Some((_, counts)) = self.buckets.back_mut() {
            counts[index] += 1;
            self.totals[index] += 1;
        }
    }
    pub fn stats(&mut self, now: f64) -> Stats {
        self.expire(now);
        let [ok, fail, timeout, reject, slow] = self.totals;
        let total = ok + fail + timeout;
        let rate = |n: u64| {
            if total == 0 {
                0.0
            } else {
                n as f64 / total as f64
            }
        };
        (
            total,
            ok,
            fail,
            timeout,
            reject,
            slow,
            rate(fail + timeout),
            rate(slow),
        )
    }
    pub fn alarm(
        &mut self,
        now: f64,
        minimum: f64,
        fail: f64,
        slow: f64,
    ) -> Option<(&'static str, f64, u64)> {
        let (n, .., f, s) = self.stats(now);
        if n as f64 >= minimum {
            if f >= fail {
                return Some(("failure_rate", f, n));
            }
            if s >= slow {
                return Some(("slow_call_rate", s, n));
            }
        }
        None
    }
}

const CLOSED: u8 = 0;
const OPEN: u8 = 1;
const HALF_OPEN: u8 = 2;

#[derive(Default)]
#[cfg_attr(
    feature = "python",
    pyclass(module = "xcagi_core", subclass, get_all, set_all)
)]
pub struct BreakerState {
    _phase: u8,
    _failure_count: i64,
    _success_count: i64,
    _half_open_calls: i64,
    _last_failure_time: Option<f64>,
}

#[cfg_attr(feature = "python", pymethods)]
impl BreakerState {
    #[cfg(feature = "python")]
    #[new]
    #[pyo3(signature=(*_args, **_kwargs))]
    fn new(_args: &Bound<'_, PyTuple>, _kwargs: Option<&Bound<'_, PyDict>>) -> Self {
        Self::default()
    }
    #[cfg(feature = "python")]
    #[getter]
    fn _closed(&self) -> bool {
        self._phase == CLOSED
    }
    #[cfg(feature = "python")]
    #[getter]
    fn _half_open(&self) -> bool {
        self._phase == HALF_OPEN
    }
    pub fn _transition(&mut self, phase: u8, now: Option<f64>) {
        self._phase = phase;
        if phase == OPEN {
            self._last_failure_time = now;
        } else {
            self._half_open_calls = 0;
            self._success_count = 0;
            if phase == CLOSED {
                self._failure_count = 0;
            }
        }
    }
    /// None grants the transition probe without consuming half-open quota.
    pub fn _admit(&mut self, quota: f64, timeout: f64, elapsed: Option<f64>) -> Option<bool> {
        match self._phase {
            OPEN if elapsed.is_some_and(|t| t > timeout) => None,
            OPEN => Some(false),
            HALF_OPEN if (self._half_open_calls as f64) < quota => {
                self._half_open_calls = self._half_open_calls.saturating_add(1);
                Some(true)
            }
            HALF_OPEN => Some(false),
            _ => Some(true),
        }
    }
    pub fn _success(&mut self, threshold: f64) -> bool {
        match self._phase {
            HALF_OPEN => {
                self._success_count = self._success_count.saturating_add(1);
                self._success_count as f64 >= threshold
            }
            CLOSED if self._failure_count > 0 => {
                self._failure_count = 0;
                false
            }
            _ => false,
        }
    }
    pub fn _failure(&mut self, threshold: f64) -> Option<&'static str> {
        self._failure_count = self._failure_count.saturating_add(1);
        match self._phase {
            HALF_OPEN => Some("half_open_failure"),
            CLOSED if self._failure_count as f64 >= threshold => {
                Some("consecutive_failure_threshold")
            }
            CLOSED => Some("window"),
            _ => None,
        }
    }
}

#[test]
fn rejects_do_not_change_rates_or_survive_eviction() {
    let mut w = BreakerWindow::new(2.0, 1.0, 2);
    w.record(1.0, 0);
    w.record(1.1, 2);
    w.record(1.2, 3);
    w.record(1.3, 4);
    assert_eq!(w.alarm(3.0, 2.0, 0.5, 0.5), Some(("failure_rate", 0.5, 2)));
    assert_eq!(w.stats(3.01), (0, 0, 0, 0, 0, 0, 0.0, 0.0));
    w.record(4.1, 1);
    w.record(5.0, 0);
    w.record(6.0, 0);
    assert_eq!(w.stats(6.0).0, 2);
}

#[test]
fn recovery_probe_is_free_but_not_early() {
    let mut b = BreakerState::default();
    assert_eq!(b._failure(1.0), Some("consecutive_failure_threshold"));
    b._transition(OPEN, Some(10.0));
    assert_eq!(b._admit(1.0, 1.0, Some(1.0)), Some(false));
    assert_eq!(b._admit(1.0, 1.0, Some(1.01)), None);
    b._transition(HALF_OPEN, None);
    assert_eq!(b._admit(1.0, 1.0, None), Some(true));
    assert_eq!(b._admit(1.0, 1.0, None), Some(false));
    assert_eq!(b._failure(10.0), Some("half_open_failure"));
}
