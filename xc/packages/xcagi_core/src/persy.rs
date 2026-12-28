//! Keep recall evidence on each authorized source, never on a vector replica.
use regex::Regex;
use std::{
    collections::{HashMap, HashSet},
    sync::LazyLock,
};

// Knowledge-pack bigrams cannot cross punctuation. Unlike direct MemoryV2
// recall, only an isolated Han character contributes a unigram.
pub fn words(text: &str) -> impl Iterator<Item = &str> {
    static ASCII: LazyLock<Regex> = LazyLock::new(|| Regex::new("[a-z0-9_]+").unwrap());
    static HAN: LazyLock<Regex> = LazyLock::new(|| Regex::new("[一-鿿]+").unwrap());
    ASCII
        .find_iter(text)
        .map(|m| m.as_str())
        .chain(HAN.find_iter(text).flat_map(|m| {
            // U+4E00..U+9FFF always occupies three bytes per character.
            let run = m.as_str();
            let width = 6.min(run.len());
            (0..=run.len() - width)
                .step_by(3)
                .map(move |i| &run[i..i + width])
        }))
}

/// Ordered query terms preserve ties. Retain matching sections, never their text.
pub struct KnowledgeRanker {
    index: HashMap<String, usize>,
    postings: Vec<Vec<(usize, bool)>>,
    lengths: Vec<usize>,
}
impl KnowledgeRanker {
    pub fn new(terms: impl IntoIterator<Item = String>) -> Self {
        let mut index = HashMap::new();
        for term in terms {
            let next = index.len();
            index.entry(term).or_insert(next);
        }
        Self {
            postings: vec![vec![]; index.len()],
            index,
            lengths: vec![],
        }
    }

    pub fn add(&mut self, text: &str) {
        let end = text
            .find([
                '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}',
                '\u{2029}',
            ])
            .unwrap_or(text.len());
        let (heading, body) = text.split_at(end);
        let mut bag = HashSet::new();
        for (title, part) in [(true, heading), (false, body)] {
            for term in words(part) {
                if bag.insert(term) {
                    if let Some(&k) = self.index.get(term) {
                        self.postings[k].push((self.lengths.len(), title));
                    }
                }
            }
        }
        self.lengths.push(bag.len());
    }

    pub fn ranked(self) -> Vec<usize> {
        let Self {
            postings, lengths, ..
        } = self;
        let mut scores = vec![0.; lengths.len()];
        for hits in postings {
            let weight = (1. + lengths.len() as f64 / (1. + hits.len() as f64)).ln();
            for (i, title) in hits {
                scores[i] += if title { weight * 4. } else { weight };
            }
        }
        let mut ranked = Vec::new();
        for (i, score) in scores.iter_mut().enumerate() {
            if *score > 0. {
                *score /= 1. + 0.003 * lengths[i].saturating_sub(40) as f64;
                ranked.push(i);
            }
        }
        ranked.sort_by(|&i, &j| scores[j].total_cmp(&scores[i]));
        ranked
    }
}

#[test]
fn knowledge_matches_do_not_cross_punctuation_or_double_count_titles() {
    let mut rank = KnowledgeRanker::new(words("北京").map(str::to_owned));
    for text in ["北、京", "城市\n北京", "北京\n北京", "北京"] {
        rank.add(text);
    }
    assert_eq!(rank.ranked(), [2, 3, 1]);
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{words, KnowledgeRanker};
    use crate::{
        memory_graph::{key, object},
        verification::Row,
    };
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet, PyString},
    };
    type Obj<'py> = Bound<'py, PyAny>;
    type Hit<'py> = (Obj<'py>, Row<'py>, Obj<'py>, Obj<'py>);

    /// Input is already revision-fenced and ERP-checked. Historical views never
    /// produce planner chunks, even if the current source is eligible.
    #[pyfunction]
    fn persy_projection<'py>(
        py: Python<'py>,
        hits: Vec<Hit<'py>>,
        review_only: bool,
    ) -> PyResult<(Vec<Row<'py>>, Vec<Row<'py>>)> {
        let mut memories = Vec::with_capacity(hits.len());
        let mut chunks = Vec::new();
        let source = intern!(py, "对话记忆");
        for (score, row, path, owner) in hits {
            let public = row.copy()?;
            public.set_item(intern!(py, "score"), &score)?;
            if path.is_truthy()? {
                public.set_item(intern!(py, "relation_path"), path)?;
            }
            if review_only {
                public.set_item(intern!(py, "eligible_for_planner"), false)?;
                public.set_item(intern!(py, "historical"), true)?;
            } else {
                let relation = intern!(py, "relation_path");
                let meta = object!(py, row;
                    memory_id, memory_type, scope, status, eligible_for_planner, source_policy;
                    source_memory_id: dict_field!(&row,"memory_id"),
                    source_revision: dict_field!(&row,"revision"),
                    source_owner_id: owner, source: source, updated_at: dict_field!(&row,"updated_at"),
                    relation_path: public.get_item(relation)?.unwrap_or_else(|| PyList::empty(py).into_any()),
                );
                let proof = dict_field!(&row, "erp_fact_verification");
                if proof.is_truthy()? {
                    meta.set_item(intern!(py, "erp_fact_verification"), proof)?;
                }
                let text = key(&row, intern!(py, "statement"))?;
                chunks.push(object!(py; text:text, source:source, score:score, metadata:meta));
            }
            memories.push(public);
        }
        Ok((memories, chunks))
    }

    #[pyfunction]
    fn rank_knowledge(
        query: &Bound<'_, PyString>,
        stop: &Obj<'_>,
        texts: &Obj<'_>,
    ) -> PyResult<Vec<usize>> {
        let terms = PySet::new(query.py(), words(&query.to_string_lossy()))?;
        // Keep the host's term order so equal floating point totals stay tied.
        let query = terms.call_method1("difference", (stop,))?;
        let terms = query.cast::<PySet>()?;
        if terms.is_empty() {
            return Ok(vec![]);
        }
        let mut rank = KnowledgeRanker::new(
            terms
                .iter()
                .map(|t| t.extract())
                .collect::<PyResult<Vec<String>>>()?,
        );
        for item in texts.try_iter()? {
            rank.add(&item?.cast::<PyString>()?.to_string_lossy());
        }
        Ok(rank.ranked())
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(persy_projection, m)?)?;
        m.add_function(wrap_pyfunction!(rank_knowledge, m)?)
    }
}
