//! Match only host-authorized dialogue rows, in source order. SQL scope,
//! revision checks and live execution leases remain with the caller.
use crate::verification::{child, text, Row};
use pyo3::{
    prelude::*,
    types::{PyDict, PyList, PySet, PyString},
};

type Pair<'py> = (Option<Row<'py>>, Option<Row<'py>>, bool, Option<Row<'py>>);

/// The receipt binds the admitted input even after transcript pruning. For
/// output the first visible assistant wins, including interrupted replies.
#[pyfunction]
fn dialogue_turn<'py>(data: &Row<'py>, id: &Bound<'py, PyAny>) -> PyResult<Pair<'py>> {
    if !id.is_truthy()? {
        return Ok((None, None, false, None));
    }
    let mut user = None;
    let mut stored = None;
    if let Some(rows) = data.get_item("turns")? {
        for row in rows.try_iter()? {
            let row = row?.cast_into::<PyDict>()?;
            if !dict_field!(&row, "turn_id").eq(id)? {
                continue;
            }
            if user.is_none() && text(&row, "role", "user")? {
                user = Some(row);
            } else if stored.is_none() && text(&row, "role", "assistant")? {
                stored = Some(row);
            }
            if user.is_some() && stored.is_some() {
                break;
            }
        }
    }
    let admitted = user.is_some();
    let mut reply = stored.clone();
    let receipt = match child(data, "receipts")? {
        Some(rows) => rows
            .get_item(id)?
            .and_then(|row| row.cast_into::<PyDict>().ok()),
        None => None,
    };
    if let Some(receipt) = receipt {
        let input = PyDict::new(data.py());
        input.set_item("role", "user")?;
        input.set_item("content", dict_field!(&receipt, "message"))?;
        input.set_item(
            "input_fingerprint",
            dict_field!(&receipt, "input_fingerprint"),
        )?;
        input.set_item("turn_id", id)?;
        user = Some(input);
        if reply.is_none() && child(&receipt, "payload")?.is_some() {
            reply = Some(receipt);
        }
    }
    Ok((user, reply, admitted, stored))
}

/// A transcript assistant anywhere, or a durable reply, rules out abandonment.
/// Return source positions so the host checks leases only for real candidates.
#[pyfunction]
fn dialogue_pending<'py>(data: &Row<'py>) -> PyResult<Vec<(usize, Bound<'py, PyAny>)>> {
    let settled = PySet::empty(data.py())?;
    if let Some(receipts) = child(data, "receipts")? {
        for (id, raw) in receipts.iter() {
            if let Ok(row) = raw.cast::<PyDict>() {
                if child(row, "payload")?.is_some() {
                    settled.add(id)?;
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
            settled.add(id)?;
        } else if text(&row, "role", "user")? && id.is_truthy()? {
            pending.push((index, id));
        }
    }
    let mut missing = Vec::new();
    for (index, id) in pending {
        if !settled.contains(id.str()?)? {
            if id.is_instance_of::<PyString>() {
                settled.add(&id)?;
            }
            missing.push((index, id));
        }
    }
    Ok(missing)
}

/// Preserve the first admitted input and the last SQL receipt. A late user
/// cannot retroactively bind a response that preceded it in the snapshot.
#[pyfunction]
fn dialogue_receipts<'py>(turns: &Bound<'py, PyList>) -> PyResult<Row<'py>> {
    let inputs = PyDict::new(turns.py());
    let receipts = PyDict::new(turns.py());
    for raw in turns {
        let row = raw.cast::<PyDict>()?;
        let id = dict_field!(row, "turn_id");
        if !id.is_truthy()? {
            continue;
        }
        if text(row, "role", "user")? {
            if !inputs.contains(&id)? {
                inputs.set_item(id, row)?;
            }
            continue;
        }
        let receipt = row.copy()?;
        if let Some(input) = inputs.get_item(&id)? {
            let input = input.cast::<PyDict>()?;
            receipt.set_item("message", dict_field!(input, "content"))?;
            receipt.set_item("input_fingerprint", dict_field!(input, "input_fingerprint"))?;
        } else {
            receipt.set_item("message", "")?;
            let empty = PyDict::new(turns.py());
            empty.set_item("content", "")?;
            inputs.set_item(&id, empty)?;
        }
        receipts.set_item(id, receipt)?;
    }
    Ok(receipts)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dialogue_turn, m)?)?;
    m.add_function(wrap_pyfunction!(dialogue_pending, m)?)?;
    m.add_function(wrap_pyfunction!(dialogue_receipts, m)?)
}
