//! Scan one authorized MemoryV2 snapshot in recorded order. Corrections and
//! tombstones stay authoritative even after external indexes are rebuilt.
pub type Conflict = (usize, &'static str);

/// Evaluate evidence lazily. A skipped review row and rows after the first
/// conflict must never require decoding their payloads or histories.
pub enum Check<K> {
    Own(K),
    Fingerprint,
    Active,
    Superseded([&'static str; 2]),
    Key(K),
}

pub fn candidate_conflict<R, K, E, S>(
    records: impl IntoIterator<Item = Result<R, E>>,
    scoped: bool,
    review: Option<&(K, K)>,
    status: impl Fn(&R) -> Result<S, E>,
    equals: impl Fn(&S, &'static str) -> Result<bool, E>,
    check: impl Fn(&R, Check<&K>) -> Result<bool, E>,
) -> Result<Option<Conflict>, E> {
    use Check::*;
    for (index, item) in records.into_iter().enumerate() {
        let row = item?;
        if let Some((id, _)) = review {
            if check(&row, Own(id))? {
                continue;
            }
        }
        let same = check(&row, Fingerprint)?;
        if same {
            let value = status(&row)?;
            let status = |s| equals(&value, s);
            let rejected = status("rejected")? || status("active")?;
            if review.is_none() && (rejected || status("pending")?) {
                return Ok(Some((index, "existing")));
            }
            if rejected || (scoped || review.is_some()) && status("deleted")? {
                return Ok(Some((index, "duplicate_or_revoked")));
            }
        }
        if (review.is_some() || scoped && !same) && check(&row, Superseded(["correct", "confirm"]))?
        {
            return Ok(Some((index, "superseded")));
        }
        if let Some((_, key)) = review {
            if check(&row, Active)? && check(&row, Key(key))? {
                return Ok(Some((index, "conflicting_active_key")));
            }
        }
    }
    Ok(None)
}

pub fn position<R, E>(
    records: impl IntoIterator<Item = Result<R, E>>,
    matches: impl Fn(&R) -> Result<bool, E>,
) -> Result<Option<(usize, R)>, E> {
    for (index, row) in records.into_iter().enumerate() {
        let row = row?;
        if matches(&row)? {
            return Ok(Some((index, row)));
        }
    }
    Ok(None)
}

pub enum Recall {
    Status(&'static str),
    Planner,
    ExcludePolicy(&'static str),
    Structured,
}

pub fn recallable<R, E>(row: &R, check: impl Fn(&R, Recall) -> Result<bool, E>) -> Result<bool, E> {
    Ok(check(row, Recall::Status("active"))?
        && check(row, Recall::Planner)?
        && check(row, Recall::ExcludePolicy("blocked"))?)
}

/// Return the original rows. Only object values may declare validity windows or edges.
pub fn memory_records<R, E>(
    records: impl IntoIterator<Item = Result<R, E>>,
    check: impl Fn(&R, Recall) -> Result<bool, E>,
) -> Result<(Vec<R>, bool), E> {
    let mut result = vec![];
    let mut has_objects = false;
    for row in records {
        let row = row?;
        if recallable(&row, &check)? {
            has_objects = has_objects || check(&row, Recall::Structured)?;
            result.push(row);
        }
    }
    Ok((result, has_objects))
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::{Check, Recall};
    use crate::verification::{flag, Row};
    use pyo3::{intern, prelude::*, types::PyDict};
    type Value<'py> = Bound<'py, PyAny>;

    fn rows<'py>(records: &Value<'py>) -> PyResult<impl Iterator<Item = PyResult<Row<'py>>>> {
        Ok(records
            .try_iter()?
            .map(|item| Ok(item?.cast_into::<PyDict>()?)))
    }

    #[pyfunction(signature=(records, fingerprint, scoped, *, review=None))]
    fn memory_candidate_conflict(
        records: &Value<'_>,
        fingerprint: &Value<'_>,
        scoped: bool,
        review: Option<(Value<'_>, Value<'_>)>,
    ) -> PyResult<Option<super::Conflict>> {
        super::candidate_conflict(
            rows(records)?,
            scoped,
            review.as_ref(),
            |row| {
                let status = dict_field!(row, "status");
                status.hash()?;
                Ok(status)
            },
            |status, label| status.eq(label),
            |row, field| match field {
                Check::Own(id) => dict_field!(row, "memory_id").eq(id),
                Check::Fingerprint => dict_field!(row, "fingerprint").eq(fingerprint),
                Check::Active => dict_field!(row, "status").eq("active"),
                Check::Superseded(actions) => superseded(row, fingerprint, actions),
                Check::Key(key) => dict_field!(row, "key").eq(key),
            },
        )
    }

    fn superseded(
        row: &Row<'_>,
        fingerprint: &Value<'_>,
        [correct, confirm]: [&str; 2],
    ) -> PyResult<bool> {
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
            if action.eq(correct)? || action.eq(confirm)? {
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
        let found = super::position(rows(records)?, |row| {
            let raw = dict_field!(row, "memory_id");
            if exact {
                raw.eq(id)
            } else if raw.is_truthy()? {
                raw.str()?.as_any().eq(id)
            } else {
                id.eq("")
            }
        })?;
        Ok(found.map_or((-1, None), |(i, row)| (i as isize, Some(row))))
    }

    fn matches(row: &Row<'_>, rule: Recall) -> PyResult<bool> {
        match rule {
            Recall::Status(label) => dict_field!(row, "status").eq(label),
            Recall::Planner => flag(row, "eligible_for_planner", true),
            Recall::ExcludePolicy(blocked) => dict_field!(row, "source_policy").ne(blocked),
            Recall::Structured => Ok(dict_field!(row, "value").is_instance_of::<PyDict>()),
        }
    }
    #[pyfunction]
    fn is_recallable_memory(record: &Value<'_>) -> PyResult<bool> {
        record
            .cast::<PyDict>()
            .map_or(Ok(false), |row| super::recallable(row, matches))
    }

    #[pyfunction]
    fn memory_records<'py>(records: &Value<'py>) -> PyResult<(Vec<Row<'py>>, bool)> {
        let rows = records
            .try_iter()?
            .filter_map(|item| item.map(|item| item.cast_into::<PyDict>().ok()).transpose());
        super::memory_records(rows, matches)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(memory_candidate_conflict, m)?)?;
        m.add_function(wrap_pyfunction!(memory_position, m)?)?;
        m.add_function(wrap_pyfunction!(is_recallable_memory, m)?)?;
        m.add_function(wrap_pyfunction!(memory_records, m)?)
    }
}

#[test]
fn revocation_wins_before_later_rows_are_read() {
    let rows = [Ok("self"), Ok("deleted"), Err("unread")];
    let result = candidate_conflict(
        rows,
        true,
        Some(&("self", "key")),
        |row| Ok(*row),
        |s, label| Ok(*s == label),
        |row, field| {
            Ok(match field {
                Check::Own(id) => row == id,
                Check::Fingerprint => true,
                _ => unreachable!(),
            })
        },
    );
    assert_eq!(result, Ok(Some((1, "duplicate_or_revoked"))));
}
