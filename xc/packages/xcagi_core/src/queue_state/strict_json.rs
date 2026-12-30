//! Decode the original lifecycle receipt once. Codex state/runtime/projects.rs
//! restores stored metadata with serde_json. Here a duplicate field could
//! erase an outstanding effect, so reject duplicates before publishing a row.
use super::python::Value;
use crate::{context::Meter, memory_graph::object, verification::Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PyString},
    IntoPyObjectExt,
};
use serde::de::{self, DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};
use std::fmt;

#[derive(Clone, Copy)]
struct Strict<'py>(Python<'py>, u8);
impl<'de, 'py> DeserializeSeed<'de> for Strict<'py> {
    type Value = Value<'py>;
    fn deserialize<D: Deserializer<'de>>(self, decoder: D) -> Result<Self::Value, D::Error> {
        if self.1 == 0 {
            return Err(de::Error::custom("lifecycle JSON exceeds native depth"));
        }
        decoder.deserialize_any(self)
    }
}

impl<'de, 'py> Visitor<'de> for Strict<'py> {
    type Value = Value<'py>;
    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("strict lifecycle JSON with 64-bit integers and UTF-8 text")
    }
    fn visit_bool<E: de::Error>(self, v: bool) -> Result<Self::Value, E> {
        v.into_bound_py_any(self.0).map_err(E::custom)
    }
    fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
        v.into_bound_py_any(self.0).map_err(E::custom)
    }
    fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
        v.into_bound_py_any(self.0).map_err(E::custom)
    }
    fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
        Ok(PyString::new(self.0, v).into_any())
    }
    fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> {
        Ok(self.0.None().into_bound(self.0))
    }
    fn visit_seq<S: SeqAccess<'de>>(self, mut sequence: S) -> Result<Self::Value, S::Error> {
        let out = PyList::empty(self.0);
        while let Some(v) = sequence.next_element_seed(Strict(self.0, self.1 - 1))? {
            out.append(v).map_err(de::Error::custom)?;
        }
        Ok(out.into_any())
    }
    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Self::Value, M::Error> {
        let out = PyDict::new(self.0);
        // The private result dictionary is also the decoded-key set. No second
        // hash table or reparse, even for wide nested objects and escaped keys.
        while let Some(key) = map.next_key_seed(self)? {
            let value = map.next_value_seed(Strict(self.0, self.1 - 1))?;
            let size = out.len();
            out.set_item(key, value).map_err(de::Error::custom)?;
            if out.len() == size {
                return Err(de::Error::custom("duplicate lifecycle receipt field"));
            }
        }
        Ok(out.into_any())
    }
}

fn parse<'py>(payload: &Value<'py>) -> Option<Value<'py>> {
    let text = payload.cast_exact::<PyString>().ok()?.to_str().ok()?;
    let mut decoder = serde_json::Deserializer::from_str(text);
    let value = Strict(payload.py(), 64).deserialize(&mut decoder).ok()?;
    decoder.end().ok()?;
    Some(value)
}

#[pyfunction]
fn strict_receipt_json_safe(payload: &Value<'_>) -> bool {
    parse(payload).is_some()
}

#[pyfunction]
fn queue_empty_body(py: Python<'_>) -> PyResult<Row<'_>> {
    Ok(
        object!(py; effects: PyList::empty(py), approver: "", approval_requested_at: "",
        history: PyList::empty(py), available_at: ""),
    )
}

/// Historical numbers, byte strings, deep input and diagnostics still belong
/// to the host JSON codec. Both codecs share this one receipt shape check.
#[pyfunction]
fn queue_checked_receipt<'py>(
    payload: &Value<'py>,
    native: bool,
    legacy: &Value<'py>,
    error: &Value<'py>,
) -> PyResult<Row<'py>> {
    let py = payload.py();
    let loaded = match native.then(|| parse(payload)).flatten() {
        Some(value) => value,
        None => legacy.call1((payload,))?,
    };
    let invalid = || {
        error
            .call1(("审批原始回执无效，需核对原始记录",))
            .map(PyErr::from_value)
    };
    let Ok(row) = loaded.cast_into::<PyDict>() else {
        return Err(invalid()?);
    };
    if row
        .get_item(intern!(py, "history"))?
        .is_some_and(|v| !v.is_instance_of::<PyList>())
    {
        return Err(invalid()?);
    }
    if let Some(effects) = row.get_item(intern!(py, "effects"))? {
        let bad_effect = || {
            error
                .call1(("原执行回执格式异常，需核对原始记录",))
                .map(PyErr::from_value)
        };
        let Ok(items) = effects.cast::<PyList>() else {
            return Err(bad_effect()?);
        };
        for item in items {
            if !item.nonblank()? {
                return Err(bad_effect()?);
            }
        }
    }
    Ok(row)
}

native_functions!(pub(super) register; strict_receipt_json_safe, queue_empty_body, queue_checked_receipt);

#[test]
fn rejects_ambiguous_and_unsupported_values() {
    Python::initialize();
    Python::attach(|py| {
        let qualifies = |s: &str| strict_receipt_json_safe(PyString::new(py, s).as_any());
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
    });
}
