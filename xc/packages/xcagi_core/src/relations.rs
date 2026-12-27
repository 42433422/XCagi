//! MemoryV2 evidence traversal. Preserve first discovery, as Codex memory
//! citations do for rollout IDs. No name or recorded ID may cross a scope.
use pyo3::{
    prelude::*,
    pybacked::{PyBackedBytes, PyBackedStr},
};
use std::collections::{BTreeMap, HashMap, VecDeque};

type Entity = (PyBackedBytes, PyBackedStr, PyBackedBytes);
type Hit = (usize, Option<usize>, String, bool, Vec<u8>);

#[pyfunction]
fn relation_mentions(query: &[u8], name: &[u8]) -> bool {
    if name.is_empty() {
        return true;
    }
    let word = |b: u8| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_';
    let bounded = name.iter().all(|&b| word(b) || b" .-".contains(&b));
    let finder = memchr::memmem::Finder::new(name);
    let mut start = 0;
    while let Some(offset) = finder.find(&query[start..]) {
        let i = start + offset;
        let end = i + name.len();
        if !bounded || (i == 0 || !word(query[i - 1])) && (end == query.len() || !word(query[end]))
        {
            return true;
        }
        start = i + 1; // Overlapping names can have different word boundaries.
    }
    false
}

/// Ordered entity keys and ordered records make equal-length paths deterministic.
/// Return parent record indices so the host projects original evidence only.
#[pyfunction]
fn relation_walk(
    query: &[u8],
    rows: Vec<BTreeMap<Entity, PyBackedBytes>>,
    hops: u8,
) -> (Vec<Hit>, bool) {
    let mut graph = HashMap::<_, (bool, Vec<usize>)>::with_capacity(rows.len());
    let mut queue = VecDeque::new();
    for (i, entities) in rows.iter().enumerate() {
        for (key, name) in entities {
            let (seed, links) = graph.entry(key).or_default();
            if !*seed && relation_mentions(query, name) {
                *seed = true;
                queue.push_back((key, None, 1));
            }
            links.push(i);
        }
    }
    queue.make_contiguous().sort_unstable();
    let mut seen = vec![false; rows.len()];
    let mut hits = Vec::new();
    while let Some((key, parent, depth)) = queue.pop_front() {
        if depth > hops.min(3) {
            break;
        }
        let Some((_, links)) = graph.remove(key) else {
            continue;
        };
        for i in links {
            if std::mem::replace(&mut seen[i], true) {
                continue;
            }
            if hits.len() == 160 {
                return (hits, true);
            }
            let recorded = key.2.starts_with(b"id:");
            let name = rows[i][key].to_vec();
            hits.push((i, parent, key.1.to_string(), recorded, name));
            queue.extend(rows[i].keys().map(|k| (k, Some(i), depth + 1)));
        }
    }
    (hits, false)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(relation_walk, m)?)?;
    m.add_function(wrap_pyfunction!(relation_mentions, m)?)
}
