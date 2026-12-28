//! Lossless streaming UTF-8 preflight for XCAGI delimited file import.
//! It validates bytes only; the existing codec/CSV reader still emits source facts.
#[cfg(feature = "python")]
use pyo3::prelude::*;

#[cfg_attr(feature = "python", pyclass)]
pub struct DelimitedUtf8Probe {
    tail: [u8; 4],
    tail_len: usize,
    failed: bool,
}
impl Default for DelimitedUtf8Probe {
    fn default() -> Self {
        Self {
            tail: [0; 4],
            tail_len: 0,
            failed: false,
        }
    }
}

impl DelimitedUtf8Probe {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn feed(&mut self, mut chunk: &[u8]) -> bool {
        if self.failed {
            return false;
        }
        if self.tail_len != 0 {
            // from_utf8 reported only an incomplete, otherwise valid suffix.
            let width = match self.tail[0] {
                0xc2..=0xdf => 2,
                0xe0..=0xef => 3,
                0xf0..=0xf4 => 4,
                _ => {
                    self.failed = true;
                    return false;
                }
            };
            let take = (width - self.tail_len).min(chunk.len());
            self.tail[self.tail_len..self.tail_len + take].copy_from_slice(&chunk[..take]);
            self.tail_len += take;
            chunk = &chunk[take..];
            match std::str::from_utf8(&self.tail[..self.tail_len]) {
                Ok(_) => self.tail_len = 0,
                Err(error) if error.error_len().is_none() => return true,
                Err(_) => {
                    self.failed = true;
                    return false;
                }
            }
        }
        match std::str::from_utf8(chunk) {
            Ok(_) => true,
            Err(error) if error.error_len().is_none() => {
                let tail = &chunk[error.valid_up_to()..];
                self.tail[..tail.len()].copy_from_slice(tail);
                self.tail_len = tail.len();
                true
            }
            Err(_) => {
                self.failed = true;
                false
            }
        }
    }

    pub fn finish(&self) -> bool {
        !self.failed && self.tail_len == 0
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl DelimitedUtf8Probe {
    #[new]
    fn py_new() -> Self {
        Self::new()
    }
    #[pyo3(name = "feed")]
    fn py_feed(&mut self, chunk: &[u8]) -> bool {
        self.feed(chunk)
    }
    #[pyo3(name = "finish")]
    fn py_finish(&self) -> bool {
        self.finish()
    }
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<DelimitedUtf8Probe>()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn valid_and_invalid_sequences_match_whole_string_at_every_split() {
        let cases: &[&[u8]] = &[
            b"",
            b"ascii",
            "中文💡\u{feff}\0".as_bytes(),
            b"\xef\xbb\xbf",
            b"ok\xf0\x9f\x92",
            b"\xe0\x80\x80",
            b"\xed\xa0\x80",
            b"\xf4\x90\x80\x80",
            b"\xc2x",
            b"\xff",
            b"\xc0\xaf",
        ];
        for bytes in cases {
            for width in 1..=bytes.len().max(1) {
                let mut validator = DelimitedUtf8Probe::new();
                let valid =
                    bytes.chunks(width).all(|part| validator.feed(part)) && validator.finish();
                assert_eq!(
                    valid,
                    std::str::from_utf8(bytes).is_ok(),
                    "{bytes:?} width={width}"
                );
            }
        }
    }

    #[test]
    fn incomplete_and_invalid_are_not_a_finished_stream() {
        let mut validator = DelimitedUtf8Probe::new();
        assert!(validator.feed(b"\xe4"));
        assert!(!validator.finish());
        assert!(validator.feed(b"\xb8"));
        assert!(validator.feed(b"\xad"));
        assert!(validator.finish());
        assert!(!validator.feed(b"\xff"));
        assert!(!validator.feed(b"abc"));
        assert!(!validator.finish());
    }
}
