//! Deterministic header scoring and one-to-one assignment for XCAGI business ETL.
//! Host supplies Unicode-normalized keys from its existing table parser.
use std::cmp::{Ordering, Reverse};

pub fn score(keys: &[String], candidates: &[String]) -> u8 {
    let Some(full) = keys.first() else { return 0 };
    let leaf = keys.get(1).unwrap_or(full);
    let contextual = keys.get(2..).unwrap_or_default();
    let mut best = 0;
    for key in candidates.iter().filter(|key| !key.is_empty()) {
        if full == key {
            return 98;
        }
        if contextual.contains(key) {
            best = best.max(95);
        }
        if leaf == key {
            best = best.max(84);
        }
        if key.chars().nth(1).is_some() && (full.contains(key) || key.contains(full)) {
            best = best.max(76);
        }
    }
    best
}

pub fn assign(
    headers: &[Vec<String>],
    fields: &[Vec<String>],
    required_ranks: &[usize],
    minimum: f64,
    reverse_ties: bool,
) -> Vec<(f64, usize, usize)> {
    let mut pairs = Vec::new();
    for (field_idx, candidates) in fields.iter().enumerate() {
        for (header_idx, keys) in headers.iter().enumerate() {
            let score = score(keys, candidates);
            if (f64::from(score) / 100.0).partial_cmp(&minimum) != Some(Ordering::Less) {
                pairs.push((score, field_idx, header_idx));
            }
        }
    }
    if reverse_ties {
        pairs.sort_unstable_by_key(|&(s, f, h)| (Reverse(s), Reverse(f), Reverse(h)));
    } else {
        pairs.sort_unstable_by_key(|&(s, f, h)| (Reverse(s), required_ranks[f], f, h));
    }
    let mut used_fields = vec![false; fields.len()];
    let mut used_headers = vec![false; headers.len()];
    pairs
        .into_iter()
        .filter_map(|(score, field, header)| {
            if used_fields[field] || used_headers[header] {
                return None;
            }
            used_fields[field] = true;
            used_headers[header] = true;
            Some((f64::from(score) / 100.0, field, header))
        })
        .collect()
}

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{exceptions::PyValueError, prelude::*};
    #[pyfunction]
    fn elt_header_match_score(keys: Vec<String>, candidates: Vec<String>) -> f64 {
        f64::from(score(&keys, &candidates)) / 100.0
    }
    #[pyfunction]
    fn elt_assign_header_pairs(
        headers: Vec<Vec<String>>,
        fields: Vec<Vec<String>>,
        required_ranks: Vec<usize>,
        minimum: f64,
        reverse_ties: bool,
    ) -> PyResult<Vec<(f64, usize, usize)>> {
        if fields.len() != required_ranks.len() {
            return Err(PyValueError::new_err("field rank count mismatch"));
        }
        Ok(assign(
            &headers,
            &fields,
            &required_ranks,
            minimum,
            reverse_ties,
        ))
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(elt_header_match_score, m)?)?;
        m.add_function(wrap_pyfunction!(elt_assign_header_pairs, m)?)?;
        Ok(())
    }
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(test)]
mod tests {
    use super::*;
    fn keys(values: &[&str]) -> Vec<String> {
        values.iter().map(|v| v.to_string()).collect()
    }
    #[test]
    fn scores_and_unicode_substring() {
        let header = keys(&["客户信息名称", "名称", "客户名称"]);
        assert_eq!(score(&header, &keys(&["客户名称"])), 95);
        assert_eq!(score(&header, &keys(&["名称"])), 84);
        assert_eq!(score(&header, &keys(&["客户"])), 76);
        assert_eq!(score(&header, &keys(&["客"])), 0);
        assert_eq!(score(&header, &keys(&["名称", "客户信息名称"])), 98);
    }
    #[test]
    fn tie_order_and_unique_assignments() {
        let headers = vec![keys(&["名称"]), keys(&["名称"])];
        let fields = headers.clone();
        assert_eq!(
            assign(&headers, &fields, &[1, 0], 0.75, false),
            vec![(0.98, 1, 0), (0.98, 0, 1)]
        );
        assert_eq!(
            assign(&headers, &fields, &[1, 0], 0.75, true),
            vec![(0.98, 1, 1), (0.98, 0, 0)]
        );
    }
}
