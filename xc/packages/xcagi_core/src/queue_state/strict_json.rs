//! Qualify the original SQL lifecycle JSON for the existing native decoder.
//! This is deliberately NOT an alternate recovery/authorization policy. False
//! means the host must use its original strict CPython compatibility parser.
use pyo3::{prelude::*, types::PyString};
use serde::de::{self, DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};
use std::{borrow::Cow, collections::HashSet, fmt};

struct Key;
impl<'de> DeserializeSeed<'de> for Key {
    type Value = Cow<'de, str>;
    fn deserialize<D: Deserializer<'de>>(self, decoder: D) -> Result<Self::Value, D::Error> {
        decoder.deserialize_str(self)
    }
}
impl<'de> Visitor<'de> for Key {
    type Value = Cow<'de, str>;
    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a decoded JSON object key")
    }
    fn visit_borrowed_str<E: de::Error>(self, key: &'de str) -> Result<Self::Value, E> {
        Ok(Cow::Borrowed(key))
    }
    fn visit_str<E: de::Error>(self, key: &str) -> Result<Self::Value, E> {
        Ok(Cow::Owned(key.to_owned()))
    }
}

struct Strict(u8);
impl<'de> DeserializeSeed<'de> for Strict {
    type Value = ();
    fn deserialize<D: Deserializer<'de>>(self, decoder: D) -> Result<(), D::Error> {
        if self.0 == 0 {
            return Err(de::Error::custom("lifecycle JSON exceeds native depth"));
        }
        decoder.deserialize_any(self)
    }
}
impl<'de> Visitor<'de> for Strict {
    type Value = ();
    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("strict lifecycle JSON with 64-bit integers and UTF-8 text")
    }
    fn visit_bool<E: de::Error>(self, _: bool) -> Result<(), E> {
        Ok(())
    }
    fn visit_i64<E: de::Error>(self, _: i64) -> Result<(), E> {
        Ok(())
    }
    fn visit_u64<E: de::Error>(self, _: u64) -> Result<(), E> {
        Ok(())
    }
    fn visit_str<E: de::Error>(self, _: &str) -> Result<(), E> {
        Ok(())
    }
    fn visit_unit<E: de::Error>(self) -> Result<(), E> {
        Ok(())
    }
    fn visit_seq<S: SeqAccess<'de>>(self, mut sequence: S) -> Result<(), S::Error> {
        while sequence.next_element_seed(Strict(self.0 - 1))?.is_some() {}
        Ok(())
    }
    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<(), M::Error> {
        // Typical ledger events have five keys. Avoid heap/hash allocation for
        // that small fixed shape; large objects remain linear via a HashSet.
        let mut small: [Option<Cow<'de, str>>; 8] = std::array::from_fn(|_| None);
        let mut large: Option<HashSet<Cow<'de, str>>> = None;
        let mut size = 0;
        while let Some(key) = map.next_key_seed(Key)? {
            let unique = if let Some(keys) = &mut large {
                keys.insert(key)
            } else if small[..size].iter().any(|seen| seen.as_ref() == Some(&key)) {
                false
            } else if size < small.len() {
                small[size] = Some(key);
                size += 1;
                true
            } else {
                let mut keys: HashSet<_> = small.iter_mut().filter_map(Option::take).collect();
                let inserted = keys.insert(key);
                large = Some(keys);
                inserted
            };
            if !unique {
                return Err(de::Error::custom("duplicate lifecycle receipt field"));
            }
            map.next_value_seed(Strict(self.0 - 1))?;
        }
        Ok(())
    }
}

fn qualifies(text: &str) -> bool {
    let mut decoder = serde_json::Deserializer::from_str(text);
    Strict(64).deserialize(&mut decoder).is_ok() && decoder.end().is_ok()
}

/// Do not normalize, repair, or substitute data. Unsupported numbers, non-UTF8
/// Python strings, oversized/deep JSON and all parse errors go to the original
/// compatibility path, which retains its exact CPython errors and shape checks.
#[pyfunction]
fn strict_receipt_json_safe(payload: &Bound<'_, PyAny>) -> bool {
    payload
        .cast_exact::<PyString>()
        .ok()
        .and_then(|s| s.to_str().ok())
        .is_some_and(qualifies)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(strict_receipt_json_safe, m)?)
}

#[test]
fn rejects_ambiguous_and_unsupported_values() {
    assert!(qualifies(
        r#"{"effects":["甲"],"history":[{"at":"now","count":1}]}"#
    ));
    assert!(qualifies(
        r#"{"a":18446744073709551615,"b":-9223372036854775808}"#
    ));
    assert!(!qualifies(r#"{"a":{"x":1,"\u0078":2}}"#));
    assert!(!qualifies(r#"{"a":1.25}"#));
    assert!(!qualifies(r#"{"a":18446744073709551616}"#));
    assert!(!qualifies(r#"{"x":"\ud800"}"#));
    assert!(!qualifies("{} {}"));
    assert!(!qualifies(&format!(
        "{}0{}",
        "[".repeat(70),
        "]".repeat(70)
    )));
}
