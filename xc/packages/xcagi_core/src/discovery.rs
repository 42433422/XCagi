//! As in Codex core/src/tools/handlers/tool_search.rs, score a supplied
//! catalog in one pass. Only the vocabulary is shared across requests.
#[cfg(feature = "python")]
use pyo3::{exceptions::PyValueError, prelude::*};
use regex::{Regex, RegexSet, SetMatches};
use std::{collections::HashSet, sync::LazyLock};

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
    pub fn new(domains: Vec<Vec<String>>, actions: Vec<Vec<String>>) -> Result<Self, regex::Error> {
        Ok(Self {
            domains: compile(domains)?,
            actions: compile(actions)?,
        })
    }
}

#[cfg_attr(feature = "python", pymethods)]
impl CapabilityLexicon {
    #[cfg(feature = "python")]
    #[new]
    fn py_new(domains: Vec<Vec<String>>, actions: Vec<Vec<String>>) -> PyResult<Self> {
        Self::new(domains, actions).map_err(|e| PyValueError::new_err(e.to_string()))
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
