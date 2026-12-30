//! As in Codex core/src/tools/handlers/tool_search.rs, score a supplied
//! catalog in one pass. Share vocabulary and descriptor vectors, never authority.
pub mod dense;
#[cfg(feature = "python")]
use pyo3::{exceptions::PyValueError, prelude::*};
use regex::{Regex, RegexSet, SetMatches};
use std::{
    cmp::Reverse,
    collections::{HashMap, HashSet},
    sync::LazyLock,
};

#[cfg_attr(feature = "python", pyclass(frozen))]
pub struct CapabilityLexicon {
    domains: RegexSet,
    actions: RegexSet,
}

fn compile(groups: Vec<Vec<String>>) -> Result<RegexSet, regex::Error> {
    let groups = groups.into_iter().map(|group| {
        group
            .into_iter()
            .map(|s| {
                if s.bytes().all(|b| b.is_ascii_alphanumeric()) {
                    // Match whole identifiers and the existing >=4-letter plural rule.
                    let plural = if s.len() >= 3 { "s?" } else { "" };
                    format!("(?:^|[^a-z0-9]){s}{plural}(?:$|[^a-z0-9])")
                } else {
                    regex::escape(&s)
                }
            })
            .collect::<Vec<_>>()
            .join("|")
    });
    RegexSet::new(groups)
}

fn terms(text: &str) -> HashSet<&str> {
    static WORDS: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[a-z0-9_]+|[\u3400-\u9fff]+").unwrap());
    let mut terms = HashSet::new();
    for m in WORDS.find_iter(text) {
        let word = m.as_str();
        if word.is_ascii() || word.chars().nth(1).is_none() {
            terms.insert(word);
        } else {
            // These Han runs contain only three-byte UTF-8 scalars.
            for i in (0..word.len() - 3).step_by(3) {
                terms.insert(&word[i..i + 6]);
            }
        }
    }
    let generic = |s: &str| {
        matches!(
            s,
            "查询" | "统计" | "查看" | "请问" | "一下" | "多少" | "帮我" | "数量" | "总数"
        )
    };
    if terms.iter().any(|s| !generic(s)) {
        terms.retain(|s| !generic(s));
    }
    terms
}

fn overlap(need: &SetMatches, catalog: &RegexSet, text: &str) -> usize {
    if !need.matched_any() {
        return 0;
    }
    let found = catalog.matches(text);
    need.iter().filter(|&i| found.matched(i)).count()
}

impl CapabilityLexicon {
    pub fn workflow() -> Self {
        Self::new(VOCAB.0.clone(), VOCAB.1.clone()).expect("embedded search expressions")
    }

    pub fn new(domains: Vec<Vec<String>>, actions: Vec<Vec<String>>) -> Result<Self, regex::Error> {
        Ok(Self {
            domains: compile(domains)?,
            actions: compile(actions)?,
        })
    }
}

// The host supplies only authorized descriptor text, never a principal or task.
type Vocabulary = (Vec<Vec<String>>, Vec<Vec<String>>, Vec<(String, String)>);
static VOCAB: LazyLock<Vocabulary> = LazyLock::new(|| {
    serde_json::from_str(include_str!("search_terms.json")).expect("embedded capability vocabulary")
});

fn aliases(mut text: String) -> String {
    for (from, to) in &VOCAB.2 {
        if text.contains(from) {
            text = text.replace(from, to);
        }
    }
    let clean = crate::runtime_receipts::trim(&text);
    if clean.len() == text.len() {
        text
    } else {
        clean.to_owned()
    }
}

// A preferred ready node outranks an incidental textual match. History may
// resolve ties only. Preserve component ordering for names containing periods.
pub(crate) fn priority(
    preferred: bool,
    score: usize,
    rate: Option<f64>,
) -> (bool, Reverse<usize>, Reverse<u64>) {
    let rate = rate
        .filter(|v| (0.0..=1.0).contains(v))
        .unwrap_or(0.5)
        .abs();
    (!preferred, Reverse(score), Reverse(rate.to_bits()))
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn discovery_order(
    keys: Vec<(String, String)>,
    scores: HashMap<String, usize>,
    history: HashMap<String, f64>,
    preferred: HashSet<String>,
) -> Vec<usize> {
    let mut indices: Vec<usize> = (0..keys.len()).collect();
    indices.sort_by_cached_key(|&i| {
        let (name, action) = &keys[i];
        let joined;
        let id = if action.is_empty() {
            name
        } else {
            joined = format!("{name}.{action}");
            &joined
        };
        let rank = priority(
            preferred.contains(id),
            scores.get(id).copied().unwrap_or(0),
            history.get(id).copied(),
        );
        (rank, name, action)
    });
    indices
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn merge_recall(
    scores: &Bound<'_, pyo3::types::PyDict>,
    hits: HashMap<String, f64>,
) -> PyResult<()> {
    for (id, sim) in hits {
        if let Some(value) = scores.get_item(&id)? {
            scores.set_item(id, dense::blend(value.extract()?, sim))?;
        }
    }
    Ok(())
}

#[cfg_attr(feature = "python", pymethods)]
impl CapabilityLexicon {
    #[cfg(feature = "python")]
    #[new]
    #[pyo3(signature=(domains=None,actions=None))]
    fn py_new(
        domains: Option<Vec<Vec<String>>>,
        actions: Option<Vec<Vec<String>>>,
    ) -> PyResult<Self> {
        match (domains, actions) {
            (None, None) => Ok(Self::workflow()),
            (Some(d), Some(a)) => Self::new(d, a).map_err(|e| PyValueError::new_err(e.to_string())),
            _ => Err(PyValueError::new_err("both vocabulary groups are required")),
        }
    }

    pub fn workflow_scores(
        &self,
        query: String,
        rows: Vec<(String, String, String)>,
    ) -> Vec<usize> {
        let query = aliases(query);
        let end = query
            .char_indices()
            .nth(200)
            .map_or(query.len(), |(i, _)| i);
        let rows = rows
            .into_iter()
            .map(|(id, desc, owner)| (aliases(id), aliases(desc), aliases(owner)))
            .collect();
        self.scores(&query[..end], rows)
    }

    /// Input text has been normalized by the owning catalog. No score grants access.
    pub fn scores(&self, query: &str, rows: Vec<(String, String, String)>) -> Vec<usize> {
        static WRAPPERS: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(
                "请问|麻烦|帮我|给我|查一下|看一下|查询一下|查看一下|有多少|有几个|有几家|是多少",
            )
            .unwrap()
        });
        if query.is_empty() {
            return vec![0; rows.len()];
        }
        let content = WRAPPERS.replace_all(query, " ");
        let mut tokens = terms(&content);
        if tokens.is_empty() {
            tokens = terms(query);
        }
        let domains = self.domains.matches(query);
        let actions = self.actions.matches(query);
        let length = query.chars().count();
        rows.into_iter()
            .map(|(identity, description, domain)| {
                if query == identity {
                    return 1000;
                }
                let lead = overlap(&domains, &self.domains, &identity);
                let boost = if lead > 0 {
                    200 + 24 * lead + 12 * overlap(&actions, &self.actions, &identity)
                } else {
                    0
                };
                let text = format!("{identity} {description} {domain}");
                if text.contains(query) {
                    return (100 + length + boost).min(999);
                }
                let lexical = tokens
                    .iter()
                    .filter(|t| text.contains(**t))
                    .map(|t| 10 + t.chars().count())
                    .sum::<usize>()
                    .min(60);
                if lead > 0 {
                    return (boost + lexical).min(999);
                }
                let matched = overlap(&domains, &self.domains, &text);
                if lexical == 0 && matched == 0 {
                    return 0;
                }
                (lexical + 24 * matched + 6 * overlap(&actions, &self.actions, &text)).min(99)
            })
            .collect()
    }
}

#[test]
fn exact_identity_precedes_lexical_and_domain_matches() {
    let lexicon =
        CapabilityLexicon::new(vec![vec!["orders".into(), "订单".into()]], vec![]).unwrap();
    let rows = ["orders.read", "orders.list", "preorders"]
        .map(|name| (name.into(), String::new(), String::new()));
    let scores = lexicon.scores("orders.read", rows.into());
    assert_eq!(scores[0], 1000);
    assert!(scores[1] > scores[2]);
}

#[test]
fn discovery_stays_scoped_and_preserves_exact_matches() {
    assert_eq!(aliases("  工资条 ".into()), "薪资");
    assert_eq!(dense::blend(1000, 1.), 1000);
    assert_eq!(dense::cosine(&[1.], &[1., 2.]), 0.);
    assert_eq!(dense::cosine(&[f64::MAX], &[f64::MIN_POSITIVE]), 1.);
    let rows = ["a", "b", "c"].map(|n| (n.into(), String::new()));
    let scores = HashMap::from([("a".into(), 4), ("b".into(), 4), ("hidden".into(), 1000)]);
    let rates = HashMap::from([("b".into(), 0.8), ("a".into(), -1.)]);
    assert_eq!(
        discovery_order(rows.into(), scores, rates, HashSet::from(["c".into()])),
        [2, 1, 0]
    );
}
