//! Exact workbook reconciliation for the scalar, unique-key comparison domain.
//! Pandas owns key/type/value equality normalization; no probabilistic hashes.
#[cfg(feature = "python")]
use pyo3::prelude::*;

fn integers(bytes: &[u8]) -> impl Iterator<Item = i64> + '_ {
    bytes
        .chunks_exact(8)
        .map(|chunk| i64::from_le_bytes(chunk.try_into().expect("8 bytes")))
}

#[cfg_attr(feature = "python", pyclass)]
pub struct ExcelExactDiff {
    matched: Vec<bool>,
    only_left: usize,
    only_right: usize,
    changed: Vec<bool>,
    changed_count: usize,
    expected_columns: usize,
    seen_columns: usize,
    consumed_rows: usize,
}

impl ExcelExactDiff {
    pub fn new(
        left_mapping: &[u8],
        right_len: usize,
        width: usize,
        comparable: bool,
    ) -> Result<Self, &'static str> {
        if !left_mapping.len().is_multiple_of(8) {
            return Err("invalid workbook comparison mapping");
        }
        let left_len = left_mapping.len() / 8;
        let mut matched = Vec::with_capacity(left_len);
        let mut only_left = 0;
        let mut matched_right = vec![false; right_len];
        for index in integers(left_mapping) {
            if index == -1 {
                only_left += 1;
                matched.push(false);
            } else {
                let right_index =
                    usize::try_from(index).map_err(|_| "invalid workbook comparison mapping")?;
                if right_index >= right_len || matched_right[right_index] {
                    return Err("invalid workbook comparison mapping");
                }
                matched_right[right_index] = true;
                matched.push(true);
            }
        }
        let only_right = right_len - (left_len - only_left);
        Ok(Self {
            matched,
            only_left,
            only_right,
            changed: if comparable {
                vec![false; left_len]
            } else {
                vec![]
            },
            changed_count: if comparable { 0 } else { left_len - only_left },
            expected_columns: if comparable { width } else { 0 },
            seen_columns: 0,
            consumed_rows: 0,
        })
    }

    /// Bounded aligned code chunks, in column then source-row order.
    pub fn feed(&mut self, left_codes: &[u8], right_codes: &[u8]) -> Result<(), &'static str> {
        if self.seen_columns >= self.expected_columns
            || left_codes.is_empty()
            || left_codes.len() != right_codes.len()
            || !left_codes.len().is_multiple_of(8)
        {
            return Err("invalid workbook comparison values");
        }
        let count = left_codes.len() / 8;
        let end = self
            .consumed_rows
            .checked_add(count)
            .ok_or("invalid workbook comparison values")?;
        if end > self.matched.len() {
            return Err("invalid workbook comparison values");
        }
        for k in 0..count {
            let i = self.consumed_rows + k;
            if !self.matched[i] || self.changed[i] {
                continue;
            }
            if left_codes[k * 8..(k + 1) * 8] != right_codes[k * 8..(k + 1) * 8] {
                self.changed[i] = true;
                self.changed_count += 1;
            }
        }
        self.consumed_rows = end;
        if end == self.matched.len() {
            self.seen_columns += 1;
            self.consumed_rows = 0;
        }
        Ok(())
    }

    pub fn finish(&self) -> Result<(usize, usize, usize), &'static str> {
        if self.seen_columns != self.expected_columns || self.consumed_rows != 0 {
            return Err("incomplete workbook comparison");
        }
        Ok((self.only_left, self.only_right, self.changed_count))
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl ExcelExactDiff {
    #[new]
    fn py_new(
        left_mapping: &[u8],
        right_len: usize,
        width: usize,
        comparable: bool,
    ) -> PyResult<Self> {
        Self::new(left_mapping, right_len, width, comparable)
            .map_err(pyo3::exceptions::PyValueError::new_err)
    }
    #[pyo3(name = "feed")]
    fn py_feed(&mut self, left_codes: &[u8], right_codes: &[u8]) -> PyResult<()> {
        self.feed(left_codes, right_codes)
            .map_err(pyo3::exceptions::PyValueError::new_err)
    }
    #[pyo3(name = "finish")]
    fn py_finish(&self) -> PyResult<(usize, usize, usize)> {
        self.finish()
            .map_err(pyo3::exceptions::PyValueError::new_err)
    }
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ExcelExactDiff>()
}

#[cfg(test)]
mod tests {
    use super::*;
    fn bytes(values: &[i64]) -> Vec<u8> {
        values.iter().flat_map(|n| n.to_le_bytes()).collect()
    }
    #[test]
    fn aligns_rows_and_counts_unmatched_and_modified() {
        let mut diff = ExcelExactDiff::new(&bytes(&[1, 0, -1]), 3, 2, true).unwrap();
        diff.feed(&bytes(&[10, 20, 30]), &bytes(&[10, 21, 40]))
            .unwrap();
        assert!(diff.finish().is_err());
        diff.feed(&bytes(&[1, 2, 3]), &bytes(&[1, 2, 4])).unwrap();
        assert_eq!(diff.finish(), Ok((1, 1, 1)));
        assert!(diff.feed(&bytes(&[0, 0, 0]), &bytes(&[0, 0, 0])).is_err());
        assert_eq!(
            ExcelExactDiff::new(&bytes(&[1, 0, -1]), 3, 0, false)
                .unwrap()
                .finish(),
            Ok((1, 1, 2))
        );
    }
    #[test]
    fn empty_values_and_invalid_mappings() {
        assert_eq!(
            ExcelExactDiff::new(&bytes(&[0]), 1, 0, true)
                .unwrap()
                .finish(),
            Ok((0, 0, 0))
        );
        assert!(ExcelExactDiff::new(&bytes(&[1]), 1, 0, true).is_err());
        let mut diff = ExcelExactDiff::new(&bytes(&[0]), 1, 1, true).unwrap();
        assert!(diff.feed(b"", b"").is_err());
    }
}
