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
    use crate::memory_graph::key;
    use crate::verification::{child, flag, Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyInt, PyList},
    };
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
            if exact {
                dict_field!(row, "memory_id").eq(id)
            } else {
                key(row, intern!(row.py(), "memory_id"))?.as_any().eq(id)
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

    // Indexed text and path statements are never evidence. Rehydrate every hop
    // from one authorized snapshot; employee summaries are never planner facts.
    #[pyfunction(signature=(owner, hits, current, statement, *, employee=None, admit=None))]
    fn memory_authority_hits<'py>(
        owner: &Value<'py>,
        hits: &Value<'py>,
        current: &Row<'py>,
        statement: &Value<'py>,
        employee: Option<&Value<'py>>,
        admit: Option<&Value<'py>>,
    ) -> PyResult<Vec<Row<'py>>> {
        let py = owner.py();
        let mut result = vec![];
        'hit: for hit in hits.try_iter()? {
            let Ok(hit) = hit?.cast_into::<PyDict>() else {
                continue;
            };
            let Some(meta) = child(&hit, "metadata")? else {
                continue;
            };
            if dict_field!(&meta, "source_owner_id").ne(owner)? {
                continue;
            }
            let id = key(&meta, intern!(py, "source_memory_id"))?;
            let Some(record) = current.get_item(&id)? else {
                continue;
            };
            let record = record.cast::<PyDict>()?;
            let revision = dict_field!(&meta, "source_revision");
            let expected = dict_field!(record, "revision");
            let metadata = if let Some(observe) = employee {
                if !revision.is_exact_instance_of::<PyInt>() || revision.ne(&expected)? {
                    continue;
                }
                let observation = observe.call1((owner, record))?;
                if observation.is_none() {
                    continue;
                }
                let data = observation.cast::<PyDict>()?.copy()?;
                data.set_item("source_owner_id", owner)?;
                data.set_item("source_memory_id", record.as_any().get_item("memory_id")?)?;
                data.set_item("source_revision", expected)?;
                data.set_item("status", record.as_any().get_item("status")?)?;
                data
            } else {
                let Some(allow) = admit else { continue };
                if !allow.call1((&meta,))?.is_truthy()?
                    || !revision.is_exact_instance_of::<PyInt>()
                    || revision.le(0)?
                {
                    continue;
                }
                let stale = if expected.is_truthy()? {
                    revision.ne(py.get_type::<PyInt>().call1((expected,))?)?
                } else {
                    revision.ne(1)?
                };
                if stale {
                    continue;
                }
                let data = meta.copy()?;
                let path = dict_field!(&meta, "relation_path");
                if path.is_truthy()? {
                    let Ok(steps) = path.cast::<PyList>() else {
                        continue;
                    };
                    if !(1..=3).contains(&steps.len()) {
                        continue;
                    }
                    let checked = PyList::empty(py);
                    for step in steps {
                        let Ok(step) = step.cast::<PyDict>() else {
                            continue 'hit;
                        };
                        let mid = key(step, intern!(py, "memory_id"))?;
                        let Some(prior) = current.get_item(mid)? else {
                            continue 'hit;
                        };
                        let rev = dict_field!(step, "revision");
                        if dict_field!(step, "scope").ne("owner")?
                            || !rev.is_exact_instance_of::<PyInt>()
                            || rev.ne(dict_field!(prior.cast::<PyDict>()?, "revision"))?
                        {
                            continue 'hit;
                        }
                        let entry = step.copy()?;
                        entry.set_item("statement", statement.call1((prior,))?)?;
                        checked.append(entry)?;
                    }
                    if checked
                        .get_item(checked.len().saturating_sub(1))?
                        .get_item("memory_id")?
                        .ne(id)?
                    {
                        continue;
                    }
                    data.set_item("relation_path", checked)?;
                }
                data.set_item("status", "active")?;
                data.set_item("source_policy", record.get_item("source_policy")?)?;
                data
            };
            metadata.set_item("eligible_for_planner", employee.is_none())?;
            let text = statement.call1((record,))?;
            let row = hit.copy()?;
            row.set_item("metadata", metadata)?;
            for field in ["content", "memory", "text"] {
                row.set_item(field, &text)?;
            }
            result.push(row);
        }
        Ok(result)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(memory_candidate_conflict, m)?)?;
        m.add_function(wrap_pyfunction!(memory_position, m)?)?;
        m.add_function(wrap_pyfunction!(memory_authority_hits, m)?)?;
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
