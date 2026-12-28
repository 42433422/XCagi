//! One-pass sparse ledger column evidence for XCAGI workbook navigation.
//! The host keeps its native openpyxl value formatting and source coordinates.
use std::collections::HashSet;

pub type Fact = (usize, usize, String);
pub type Spec = (usize, usize, usize, usize); // col, start, sample limit, distinct cap
pub type ColumnEvidence = (Vec<String>, usize);
pub type Run = (usize, usize, String, String);
type LedgerSpec = (usize, usize, usize);

#[derive(Default)]
struct Stats {
    sample: Vec<String>,
    seen: HashSet<String>,
}

impl Stats {
    fn add(&mut self, text: &str, sample_limit: usize, distinct_cap: usize) {
        if text.is_empty()
            || self.seen.len() >= sample_limit.max(distinct_cap)
            || self.seen.contains(text)
        {
            return;
        }
        self.seen.insert(text.to_owned());
        if self.sample.len() < sample_limit {
            self.sample.push(text.to_owned());
        }
    }
}

fn shorten_32(value: &str) -> String {
    if value.char_indices().nth(32).is_none() {
        return value.to_owned();
    }
    let end = value
        .char_indices()
        .nth(29)
        .expect("more than 32 characters")
        .0;
    format!("{}...", &value[..end])
}

#[derive(Default)]
struct Runs {
    current: Option<(String, String)>,
    start: usize,
    last_data: usize,
    count: usize,
    retained: Vec<Run>,
}

impl Runs {
    fn finish_run(&mut self, end: usize) {
        if let Some((date, order)) = &self.current {
            self.count += 1;
            if self.retained.len() <= 120 {
                self.retained
                    .push((self.start, end, date.clone(), order.clone()));
            } else if let Some(last) = self.retained.last_mut() {
                last.1 = end;
            }
        }
    }
    fn push_row(&mut self, row: usize, date: String, order: String) {
        if date.is_empty() && order.is_empty() {
            return;
        }
        let key = (date, order);
        if self.current.as_ref() != Some(&key) {
            self.finish_run(row.saturating_sub(1));
            self.current = Some(key);
            self.start = row;
        }
        self.last_data = row;
    }
}

struct Evidence<'a> {
    specs: &'a [Spec],
    stats: Vec<Stats>,
    ledger: Option<LedgerSpec>,
    runs: Runs,
    row: Option<usize>,
    date: String,
    order: String,
}

impl<'a> Evidence<'a> {
    fn new(specs: &'a [Spec], ledger: Option<LedgerSpec>) -> Self {
        Self {
            specs,
            stats: specs.iter().map(|_| Stats::default()).collect(),
            ledger,
            runs: Runs::default(),
            row: None,
            date: String::new(),
            order: String::new(),
        }
    }

    fn push(&mut self, (r, c, text): Fact) {
        for (spec, stat) in self.specs.iter().zip(self.stats.iter_mut()) {
            if c == spec.0 && r >= spec.1 {
                stat.add(&text, spec.2, spec.3);
            }
        }
        if let Some((date_c, order_c, start)) = self.ledger {
            if r < start || (c != date_c && c != order_c) {
                return;
            }
            if self.row != Some(r) {
                if let Some(previous) = self.row {
                    self.runs.push_row(
                        previous,
                        std::mem::take(&mut self.date),
                        std::mem::take(&mut self.order),
                    );
                }
                self.row = Some(r);
            }
            if c == date_c {
                self.date = shorten_32(&text);
            }
            if c == order_c {
                self.order = shorten_32(&text);
            }
        }
    }

    fn finish(mut self) -> (Vec<ColumnEvidence>, usize, Vec<Run>) {
        if let Some(previous) = self.row {
            self.runs.push_row(previous, self.date, self.order);
        }
        self.runs.finish_run(self.runs.last_data);
        let evidence = self
            .stats
            .into_iter()
            .zip(self.specs)
            .map(|(stat, spec)| (stat.sample, stat.seen.len().min(spec.3)))
            .collect();
        (evidence, self.runs.count, self.runs.retained)
    }
}

pub fn summarize(
    facts: impl IntoIterator<Item = Fact>,
    specs: &[Spec],
    ledger: Option<LedgerSpec>,
) -> (Vec<ColumnEvidence>, usize, Vec<Run>) {
    let mut evidence = Evidence::new(specs, ledger);
    for fact in facts {
        evidence.push(fact);
    }
    evidence.finish()
}

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::prelude::*;

    #[pyfunction]
    #[pyo3(signature = (facts, specs, ledger=None))]
    fn elt_ledger_column_evidence(
        facts: &Bound<'_, PyAny>,
        specs: Vec<Spec>,
        ledger: Option<LedgerSpec>,
    ) -> PyResult<(Vec<ColumnEvidence>, usize, Vec<Run>)> {
        let mut evidence = Evidence::new(&specs, ledger);
        for fact in facts.try_iter()? {
            evidence.push(fact?.extract()?);
        }
        Ok(evidence.finish())
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(elt_ledger_column_evidence, m)?)
    }
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn column_samples_and_gapped_runs_keep_original_order() {
        let facts = vec![
            (1, 1, "header".into()),
            (2, 1, "2026-01-01".into()),
            (2, 2, "0".into()),
            (4, 1, "2026-01-01".into()),
            (4, 2, "0".into()),
            (6, 1, "2026-01-02".into()),
            (6, 2, "1".into()),
            (9, 2, "2".into()),
        ];
        let (columns, count, runs) =
            summarize(facts, &[(2, 2, 2, 2), (1, 2, 8, 500)], Some((1, 2, 2)));
        assert_eq!(
            columns,
            vec![
                (vec!["0".into(), "1".into()], 2),
                (vec!["2026-01-01".into(), "2026-01-02".into()], 2)
            ]
        );
        assert_eq!(count, 3);
        assert_eq!(
            runs,
            vec![
                (2, 5, "2026-01-01".into(), "0".into()),
                (6, 8, "2026-01-02".into(), "1".into()),
                (9, 9, "".into(), "2".into())
            ]
        );
    }
    #[test]
    fn caps_run_remainder_without_losing_count() {
        let facts = (1..=200).map(|row| (row, 1, row.to_string()));
        let (_, count, runs) = summarize(facts, &[], Some((1, 1, 1)));
        assert_eq!(count, 200);
        assert_eq!(runs.len(), 121);
        assert_eq!(runs[120], (121, 200, "121".into(), "121".into()));
    }
}
