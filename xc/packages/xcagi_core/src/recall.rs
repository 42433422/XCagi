//! Scan one authorized MemoryV2 snapshot in recorded order. Corrections and
//! tombstones stay authoritative even after external indexes are rebuilt.
use crate::verification::{flag, Row};
use pyo3::{intern, prelude::*, types::PyDict};

type Value<'py> = Bound<'py, PyAny>;

/// A proposal can return an existing pending row. Historical auto-review
/// ignores only its own row and cannot revive any previously corrected value.
#[pyfunction(signature=(records, fingerprint, scoped, *, review=None))]
fn memory_candidate_conflict(
    records: &Value<'_>,
    fingerprint: &Value<'_>,
    scoped: bool,
    review: Option<(Value<'_>, Value<'_>)>,
) -> PyResult<Option<(usize, &'static str)>> {
    for (index, item) in records.try_iter()?.enumerate() {
        let item = item?;
        let row = item.cast::<PyDict>()?;
        if let Some((id, _)) = &review {
            if dict_field!(row, "memory_id").eq(id)? {
                continue;
            }
        }
        let same = dict_field!(row, "fingerprint").eq(fingerprint)?;
        if same {
            let status = dict_field!(row, "status");
            status.hash()?;
            let rejected = status.eq("rejected")? || status.eq("active")?;
            if review.is_none() && (rejected || status.eq("pending")?) {
                return Ok(Some((index, "existing")));
            }
            if rejected || (scoped || review.is_some()) && status.eq("deleted")? {
                return Ok(Some((index, "duplicate_or_revoked")));
            }
        }
        if (review.is_some() || scoped && !same) && superseded(row, fingerprint)? {
            return Ok(Some((index, "superseded")));
        }
        if let Some((_, key)) = &review {
            if dict_field!(row, "status").eq("active")? && dict_field!(row, "key").eq(key)? {
                return Ok(Some((index, "conflicting_active_key")));
            }
        }
    }
    Ok(None)
}

fn superseded(row: &Row<'_>, fingerprint: &Value<'_>) -> PyResult<bool> {
    let Some(history) = row.get_item(intern!(row.py(), "history"))? else {
        return Ok(false);
    };
    if !history.is_truthy()? {
        return Ok(false);
    }
    for event in history.try_iter()? {
        let event = event?;
        let action = event.call_method1("get", ("action",))?;
        action.hash()?;
        if action.eq("correct")? || action.eq("confirm")? {
            let prior = event.call_method1("get", ("previous",))?;
            if prior.is_truthy()?
                && prior
                    .call_method1("get", ("fingerprint",))?
                    .eq(fingerprint)?
            {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

#[pyfunction]
fn memory_position<'py>(
    records: &Value<'py>,
    id: &Value<'py>,
    exact: bool,
) -> PyResult<(isize, Option<Row<'py>>)> {
    for (i, item) in records.try_iter()?.enumerate() {
        let item = item?;
        let row = item.cast_into::<PyDict>()?;
        let raw = dict_field!(&row, "memory_id");
        let matches = if exact {
            raw.eq(id)?
        } else if raw.is_truthy()? {
            raw.str()?.as_any().eq(id)?
        } else {
            id.eq("")?
        };
        if matches {
            return Ok((i as isize, Some(row)));
        }
    }
    Ok((-1, None))
}

#[pyfunction]
fn is_recallable_memory(record: &Value<'_>) -> PyResult<bool> {
    let Ok(row) = record.cast::<PyDict>() else {
        return Ok(false);
    };
    Ok(dict_field!(row, "status").eq("active")?
        && flag(row, "eligible_for_planner", true)?
        && dict_field!(row, "source_policy").ne("blocked")?)
}

/// Non-object values cannot declare validity windows or relation edges.
/// Keep the source records, not copies of potentially stale projections.
#[pyfunction]
fn memory_records<'py>(records: &Value<'py>) -> PyResult<(Vec<Row<'py>>, bool)> {
    let mut eligible = vec![];
    let mut structured = false;
    for item in records.try_iter()? {
        let item = item?;
        if is_recallable_memory(&item)? {
            let row = item.cast_into::<PyDict>()?;
            structured = structured || dict_field!(&row, "value").is_instance_of::<PyDict>();
            eligible.push(row);
        }
    }
    Ok((eligible, structured))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(memory_candidate_conflict, m)?)?;
    m.add_function(wrap_pyfunction!(memory_position, m)?)?;
    m.add_function(wrap_pyfunction!(is_recallable_memory, m)?)?;
    m.add_function(wrap_pyfunction!(memory_records, m)?)
}
