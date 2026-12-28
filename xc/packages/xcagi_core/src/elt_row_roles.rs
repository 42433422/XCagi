//! Shared deterministic row-role decisions for XCAGI workbook/CSV input.
//! Host retains Python Unicode cleaning and semantic-key policy.
#[cfg(feature = "python")]
use pyo3::prelude::*;

const TOTAL: &[&str] = &["合计", "总计", "小计", "汇总"];
const NOTES: &[&str] = &["备注", "说明", "制表", "审核", "签字", "签名"];

fn delimited_prefix(value: &str, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|prefix| {
        value.strip_prefix(prefix).is_some_and(|suffix| {
            suffix
                .chars()
                .next()
                .is_none_or(|ch| ch.is_whitespace() || matches!(ch, ':' | '：'))
        })
    })
}

fn compact_total(first: &str, second: Option<&String>) -> bool {
    let mut chars = first
        .chars()
        .chain(second.into_iter().flat_map(|value| value.chars()))
        .filter(|ch| !ch.is_whitespace());
    matches!(
        (chars.next(), chars.next()),
        (Some('合' | '总' | '小' | '共' | '累'), Some('计')) | (Some('汇'), Some('总'))
    )
}

/// Classify footer and note together; retain the original cleaned note, not a
/// reconstructed business record. The host still decides when to emit it.
pub fn footer_note(cells: &[String]) -> (bool, String) {
    let mut populated = cells.iter().filter(|cell| !cell.is_empty());
    let Some(first) = populated.next() else {
        return (false, String::new());
    };
    let second = populated.next();
    let more = populated.next().is_some();
    // A separator between cells is whitespace, so only the first cell can
    // carry the delimited marker; the compact marker may span two cells.
    if delimited_prefix(first, TOTAL) {
        return (true, String::new());
    }
    let footer = compact_total(first, second)
        || (!more
            && (delimited_prefix(first, NOTES)
                || [
                    "本合同",
                    "本协议",
                    "合同条款",
                    "协议条款",
                    "条款:",
                    "条款：",
                ]
                .iter()
                .any(|prefix| first.starts_with(prefix))));
    if footer {
        (
            true,
            cells
                .iter()
                .filter(|cell| !cell.is_empty())
                .map(String::as_str)
                .collect::<Vec<_>>()
                .join(" "),
        )
    } else {
        (false, String::new())
    }
}

#[cfg_attr(feature = "python", pyclass)]
pub struct EltRowRoles {
    headers: Vec<Vec<String>>,
}

impl EltRowRoles {
    pub fn new(headers: Vec<Vec<String>>) -> Self {
        Self { headers }
    }

    pub fn classify(&self, cells: &[String], keys: &[String]) -> (bool, bool, String) {
        let mut total = 0;
        let mut matched = 0;
        for (index, cell) in cells.iter().enumerate() {
            if cell.is_empty() {
                continue;
            }
            total += 1;
            if let (Some(header), Some(key)) = (self.headers.get(index), keys.get(index)) {
                if header.contains(key) {
                    matched += 1;
                }
            }
        }
        let repeated = total >= 2 && (matched as f64 / total as f64) >= 0.7;
        let (footer, note) = footer_note(cells);
        (repeated, footer, note)
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl EltRowRoles {
    #[new]
    fn py_new(headers: Vec<Vec<String>>) -> Self {
        Self::new(headers)
    }
    #[pyo3(name = "classify")]
    fn py_classify(&self, cells: Vec<String>, keys: Vec<String>) -> (bool, bool, String) {
        self.classify(&cells, &keys)
    }
}

#[cfg(feature = "python")]
#[pyfunction]
fn elt_footer_note(cells: Vec<String>) -> (bool, String) {
    footer_note(&cells)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<EltRowRoles>()?;
    m.add_function(wrap_pyfunction!(elt_footer_note, m)?)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn cells(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| s.to_string()).collect()
    }
    #[test]
    fn notes_and_compact_totals_retain_expected_text() {
        assert_eq!(footer_note(&cells(&["合计", "0"])), (true, String::new()));
        assert_eq!(
            footer_note(&cells(&["合 计", "0"])),
            (true, "合 计 0".into())
        );
        assert_eq!(
            footer_note(&cells(&["备注", "foo", "bar"])),
            (false, String::new())
        );
        assert_eq!(
            footer_note(&cells(&["本合同", "原文"])),
            (true, "本合同 原文".into())
        );
        assert_eq!(footer_note(&cells(&["共计", "0"])), (true, "共计 0".into()));
    }
    #[test]
    fn repeated_header_accounts_for_unmapped_populated_cells() {
        let roles = EltRowRoles::new(vec![cells(&["产品名称", "名称"]), cells(&["数量"])]);
        assert_eq!(
            roles.classify(&cells(&["名称", "数量"]), &cells(&["名称", "数量"])),
            (true, false, String::new())
        );
        assert!(
            !roles
                .classify(&cells(&["名称", "数量", "额外"]), &cells(&["名称", "数量"]))
                .0
        );
        assert!(
            !roles
                .classify(&cells(&["名称", ""]), &cells(&["名称", ""]))
                .0
        );
    }
}
