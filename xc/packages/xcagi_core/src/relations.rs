//! MemoryV2 evidence traversal. Preserve first discovery, as Codex memory
//! citations do for rollout IDs. No name or recorded ID may cross a scope.
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    pybacked::{PyBackedBytes, PyBackedStr},
};
use std::collections::{BTreeMap, HashMap, VecDeque};

use std::hash::Hash;

pub type Entities<B, S> = BTreeMap<(B, S, B), B>;
pub type Hit = (usize, Option<usize>, String, bool, Vec<u8>);

#[cfg_attr(feature = "python", pyfunction)]
pub fn relation_mentions(query: &[u8], name: &[u8]) -> bool {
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
pub fn relation_walk<B: AsRef<[u8]> + Hash + Ord, S: AsRef<str> + Hash + Ord>(
    query: &[u8],
    rows: &[Entities<B, S>],
    hops: u8,
) -> (Vec<Hit>, bool) {
    let mut graph = HashMap::<_, (bool, Vec<usize>)>::with_capacity(rows.len());
    let mut queue = VecDeque::new();
    for (i, entities) in rows.iter().enumerate() {
        for (key, name) in entities {
            let (seed, links) = graph.entry(key).or_default();
            if !*seed && relation_mentions(query, name.as_ref()) {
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
            let recorded = key.2.as_ref().starts_with(b"id:");
            let name = rows[i][key].as_ref().to_vec();
            hits.push((i, parent, key.1.as_ref().to_owned(), recorded, name));
            queue.extend(rows[i].keys().map(|k| (k, Some(i), depth + 1)));
        }
    }
    (hits, false)
}

#[cfg(feature = "python")]
#[pyfunction(name = "relation_walk")]
fn py_walk(
    query: &[u8],
    rows: Vec<Entities<PyBackedBytes, PyBackedStr>>,
    hops: u8,
) -> (Vec<Hit>, bool) {
    relation_walk(query, &rows, hops)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_walk, m)?)?;
    m.add_function(wrap_pyfunction!(relation_mentions, m)?)
}

#[test]
fn evidence_stays_in_scope() {
    let a = ("one", "person", "id:a");
    let b = ("one", "person", "id:b");
    let rows = [
        BTreeMap::from([(a, "alice"), (b, "bob")]),
        BTreeMap::from([(("two", "person", "id:b"), "bob")]),
        BTreeMap::from([(b, "bob")]),
    ];
    let (hits, truncated) = relation_walk(b"alice", &rows, 3);
    assert!(!truncated);
    assert_eq!(hits.len(), 2);
    assert_eq!((hits[1].0, hits[1].1), (2, Some(0)));
}
