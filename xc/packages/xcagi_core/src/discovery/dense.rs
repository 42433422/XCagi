//! Only descriptor vectors may survive a query. Each cache entry is bound to
//! the embedding fingerprint, vector width and exact catalog text.
use lru::LruCache;
use std::{
    collections::HashMap,
    num::NonZeroUsize,
    sync::{LazyLock, Mutex},
};

type Key = (String, usize, String);
type Cache = LruCache<Key, Vec<f64>>;

const MIN: f64 = 0.8;

// Compensated summation preserves small residuals after cancellation.
#[derive(Default)]
struct Sum(f64, f64);
impl Sum {
    fn add(&mut self, v: f64) {
        let t = self.0 + v;
        self.1 += if self.0.abs() >= v.abs() {
            (self.0 - t) + v
        } else {
            (v - t) + self.0
        };
        self.0 = t;
    }
    fn total(self) -> f64 {
        self.0 + self.1
    }
}

pub fn cosine(a: &[f64], b: &[f64]) -> f64 {
    if a.len() != b.len() {
        return 0.;
    }
    let scale = |v: &[f64]| v.iter().fold(0_f64, |s, x| s.max(x.abs()));
    let (x, y) = (scale(a), scale(b));
    if x == 0. || y == 0. {
        return 0.;
    }
    let (mut dot, mut aa, mut bb) = (Sum::default(), Sum::default(), Sum::default());
    for (i, j) in a.iter().zip(b) {
        let (u, v) = (i / x, j / y);
        dot.add(u * v);
        aa.add(u * u);
        bb.add(v * v);
    }
    (dot.total() / (aa.total().sqrt() * bb.total().sqrt())).clamp(-1., 1.)
}

pub fn semantic_scores<E>(
    fingerprint: &str,
    query: &[f64],
    descriptors: Vec<(String, String)>,
    mut embed: impl FnMut(Vec<&str>) -> Result<Vec<Vec<f64>>, E>,
) -> Result<HashMap<String, f64>, E> {
    static CACHE: LazyLock<Mutex<Cache>> =
        LazyLock::new(|| Mutex::new(LruCache::new(NonZeroUsize::new(1024).unwrap())));
    let mut hits = HashMap::new();
    if query.is_empty() || !query.iter().all(|x| x.is_finite()) {
        return Ok(hits);
    }
    let mut score = |id: &str, vector: &[f64]| {
        let similarity = cosine(query, vector);
        if similarity.is_finite() && similarity >= MIN {
            hits.insert(id.to_owned(), similarity);
        }
    };
    let mut missing = Vec::new();
    let lock = || CACHE.lock().unwrap_or_else(|e| e.into_inner());
    {
        let mut cache = lock();
        for (id, text) in descriptors {
            let key = (fingerprint.to_owned(), query.len(), text);
            if let Some(v) = cache.get(&key) {
                score(&id, v);
            } else {
                missing.push((id, key));
            }
        }
    }
    // Never hold the cache lock across an embedding call.
    for batch in missing.chunks(64) {
        let values = embed(batch.iter().map(|(_, key)| key.2.as_str()).collect())?;
        if values.len() != batch.len() {
            continue;
        }
        let mut cache = lock();
        for ((id, key), vector) in batch.iter().zip(values) {
            if vector.len() == query.len() && vector.iter().all(|x| x.is_finite()) {
                score(id, &vector);
                cache.put(key.clone(), vector);
            }
        }
    }
    Ok(hits)
}

pub fn blend(old: usize, similarity: f64) -> usize {
    if old >= 100 || !similarity.is_finite() || similarity < MIN {
        return old;
    }
    let semantic = 20 + (40. * (similarity.min(1.) - MIN) / (1. - MIN)) as usize;
    (old.max(semantic) + if old > 0 { 8 } else { 0 }).min(99)
}

#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
#[pyfunction]
pub fn cosine_similarity(a: Vec<f64>, b: Vec<f64>) -> f64 {
    cosine(&a, &b)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn descriptor_matches(
    fingerprint: &str,
    query: Vec<f64>,
    rows: Vec<(String, String)>,
    embed: &Bound<'_, PyAny>,
) -> PyResult<HashMap<String, f64>> {
    semantic_scores(fingerprint, &query, rows, |texts| {
        embed.call1((texts,))?.extract()
    })
}
