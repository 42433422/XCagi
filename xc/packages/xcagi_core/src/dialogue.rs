//! Match only host-authorized dialogue rows, in source order. SQL scope,
//! revision checks and live execution leases remain with the caller.
use crate::history::Index;

pub type Pair<T> = (Option<T>, Option<T>, bool, Option<T>);

/// Scan only the requested turn. Stop before unrelated trailing rows, even
/// when the first visible assistant is interrupted.
pub fn turn<'a, T: Clone, E>(
    rows: impl IntoIterator<Item = Result<(&'a str, T), E>>,
    receipt: impl FnOnce() -> Result<Option<(T, Option<T>)>, E>,
) -> Result<Pair<T>, E> {
    let (mut input, mut stored) = (None, None);
    for row in rows {
        let (role, item) = row?;
        match role {
            "user" if input.is_none() => input = Some(item),
            "assistant" if stored.is_none() => stored = Some(item),
            _ => continue,
        }
        if input.is_some() && stored.is_some() {
            break;
        }
    }
    let admitted = input.is_some();
    let mut reply = stored.clone();
    if let Some((original, durable)) = receipt()? {
        input = Some(original);
        reply = reply.or(durable);
    }
    Ok((input, reply, admitted, stored))
}

/// Match candidates against the entire transcript and durable receipts. A
/// legacy non-string ID can match text but cannot claim that text identity.
pub fn pending<T: Clone, E>(
    mut settled: impl Index<T, T, E>,
    candidates: Vec<(usize, T)>,
    key: impl Fn(&T) -> Result<(T, bool), E>,
) -> Result<Vec<(usize, T)>, E> {
    let mut missing = Vec::new();
    for (index, id) in candidates {
        let (key, unique) = key(&id)?;
        if !settled.has(&key)? {
            if unique {
                settled.put(id.clone(), id.clone())?;
            }
            missing.push((index, id));
        }
    }
    Ok(missing)
}

/// A reply preceding its input permanently binds the empty input for that
/// identity. A second reply receives an explicit empty fingerprint.
pub fn receipts<K, T: Clone, E>(
    mut inputs: impl Index<K, T, E>,
    rows: impl IntoIterator<Item = Result<Option<(K, bool, T)>, E>>,
    blank: impl Fn() -> Result<T, E>,
    mut emit: impl FnMut(&K, T, Option<T>) -> Result<(), E>,
) -> Result<(), E> {
    for row in rows {
        let Some((id, user, item)) = row? else {
            continue;
        };
        if user {
            if !inputs.has(&id)? {
                inputs.put(id, item)?;
            }
        } else {
            let source = inputs.lookup(&id)?;
            let orphan = source.is_none();
            emit(&id, item, source)?;
            if orphan {
                inputs.put(id, blank()?)?;
            }
        }
    }
    Ok(())
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::verification::{child, text, Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString},
    };

    #[pyfunction]
    fn dialogue_turn<'py>(data: &Row<'py>, id: &Bound<'py, PyAny>) -> PyResult<Pair<Row<'py>>> {
        if !id.is_truthy()? {
            return Ok((None, None, false, None));
        }
        let rows = data.get_item("turns")?.map(|v| v.try_iter()).transpose()?;
        let turns = rows.into_iter().flatten().map(|row| {
            let row = row?.cast_into::<PyDict>()?;
            let role = if !dict_field!(&row, "turn_id").eq(id)? {
                ""
            } else if text(&row, "role", "user")? {
                "user"
            } else if text(&row, "role", "assistant")? {
                "assistant"
            } else {
                ""
            };
            Ok((role, row))
        });
        turn(turns, || {
            let Some(rows) = child(data, "receipts")? else {
                return Ok(None);
            };
            let Some(receipt) = rows
                .get_item(id)?
                .and_then(|v| v.cast_into::<PyDict>().ok())
            else {
                return Ok(None);
            };
            let input = PyDict::new(data.py());
            input.set_item("role", "user")?;
            input.set_item("content", dict_field!(&receipt, "message"))?;
            input.set_item(
                "input_fingerprint",
                dict_field!(&receipt, "input_fingerprint"),
            )?;
            input.set_item("turn_id", id)?;
            let payload = child(&receipt, "payload")?.is_some().then_some(receipt);
            Ok(Some((input, payload)))
        })
    }

    /// A transcript assistant anywhere, or a durable reply, rules out abandonment.
    /// Return source positions so the host checks leases only for real candidates.
    #[pyfunction]
    fn dialogue_pending<'py>(data: &Row<'py>) -> PyResult<Vec<(usize, Bound<'py, PyAny>)>> {
        let settled = PyDict::new(data.py());
        if let Some(receipts) = child(data, "receipts")? {
            for (id, raw) in receipts.iter() {
                if let Ok(row) = raw.cast::<PyDict>() {
                    if child(row, "payload")?.is_some() {
                        settled.set_item(id, data.py().None())?;
                    }
                }
            }
        }
        let mut pending = Vec::new();
        let Some(turns) = data.get_item("turns")? else {
            return Ok(pending);
        };
        for (index, raw) in turns.try_iter()?.enumerate() {
            let row = raw?.cast_into::<PyDict>()?;
            let id = dict_field!(&row, "turn_id");
            if text(&row, "role", "assistant")? && id.is_instance_of::<PyString>() {
                settled.set_item(id, data.py().None())?;
            } else if text(&row, "role", "user")? && id.is_truthy()? {
                pending.push((index, id));
            }
        }
        super::pending(settled, pending, |id| {
            if id.is_exact_instance_of::<PyString>() {
                return Ok((id.clone(), true));
            }
            Ok((id.str()?.into_any(), id.is_instance_of::<PyString>()))
        })
    }

    #[pyfunction]
    fn dialogue_receipts<'py>(turns: &Bound<'py, PyList>) -> PyResult<Row<'py>> {
        let py = turns.py();
        let receipts = PyDict::new(py);
        let rows = turns.iter().map(|raw| -> PyResult<_> {
            let row = raw.cast::<PyDict>()?;
            let id = dict_field!(row, "turn_id");
            if !id.is_truthy()? {
                return Ok(None);
            }
            Ok(Some((id, text(row, "role", "user")?, raw)))
        });
        super::receipts(
            PyDict::new(py),
            rows,
            || {
                let empty = PyDict::new(py);
                empty.set_item("content", "")?;
                Ok(empty.into_any())
            },
            |id, row, input| {
                let receipt = row.cast::<PyDict>()?.copy()?;
                if let Some(input) = input {
                    let input = input.cast::<PyDict>()?;
                    receipt.set_item(intern!(py, "message"), dict_field!(input, "content"))?;
                    receipt.set_item(
                        intern!(py, "input_fingerprint"),
                        dict_field!(input, "input_fingerprint"),
                    )?;
                } else {
                    receipt.set_item(intern!(py, "message"), "")?;
                }
                receipts.set_item(id, receipt)
            },
        )?;
        Ok(receipts)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(dialogue_turn, m)?)?;
        m.add_function(wrap_pyfunction!(dialogue_pending, m)?)?;
        m.add_function(wrap_pyfunction!(dialogue_receipts, m)?)
    }
}

#[cfg(test)]
#[test]
fn late_input_does_not_rebind_a_stored_reply() {
    let mut result = None;
    let rows =
        [(1, false, "first"), (1, true, "late"), (1, false, "last")].map(|r| Ok::<_, ()>(Some(r)));
    receipts(
        indexmap::IndexMap::new(),
        rows,
        || Ok(""),
        |_, reply, input| {
            result = Some((reply, input));
            Ok(())
        },
    )
    .unwrap();
    assert_eq!(result, Some(("last", Some(""))));
}
