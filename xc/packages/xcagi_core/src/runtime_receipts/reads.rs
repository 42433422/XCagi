//! A failed read can be shown to the user, but only a settled failure can
//! precede a later verified result in a goal review.
use super::*;

/// Like Codex remote_file_stream, reject empty non-terminal blocks and gaps.
/// Here offsets count Unicode characters, and retries must agree on the source.
pub fn attachment_segments<R: Report>(
    windows: impl IntoIterator<Item = R>,
    limit: usize,
    chars: impl Fn(&R) -> Result<usize, R::Error>,
) -> Result<Option<Vec<R>>, R::Error> {
    let mut binding: Option<(R, R, R, R)> = None;
    let mut parts = std::collections::BTreeMap::new();
    let mut total = 0;
    for row in windows {
        let (Some(c), Some(text)) = (row.required("coverage")?, row.required("text")?) else {
            return Ok(None);
        };
        let offset = |key| Ok::<_, R::Error>(c.field(key)?.bounded(limit));
        let (Some(start), Some(end), Some(size)) =
            (offset("start")?, offset("end")?, offset("parsed_chars")?)
        else {
            return Ok(None);
        };
        let parser = c.field("parser_status")?;
        let next = c.field("next_offset")?;
        let digest = c.field("parsed_sha256")?;
        if !c.no("parser_partial")?
            || !(parser.is_null() || parser.equals("complete")?)
            || c.text("status", "unknown")?
            || start >= end
            || end > size
            || chars(&text)? != end - start
            || !digest.string().is_some_and(crate::digest_text)
            || (end < size && !next.index(end)?)
            || (end == size && !next.is_null())
        {
            return Ok(None);
        }
        let (Some(name), Some(sha)) = (row.required("name")?, row.required("sha256")?) else {
            return Ok(None);
        };
        let method = c.field("method")?;
        if let Some((file, hash, parsed, parser)) = &binding {
            if size != total
                || !file.same(&name)?
                || !hash.same(&sha)?
                || !parsed.same(&digest)?
                || !parser.same(&method)?
            {
                return Ok(None);
            }
        } else {
            binding = Some((name, sha, digest, method));
            total = size;
        }
        if let Some((prior_end, old)) = parts.insert(start, (end, text.clone())) {
            if prior_end != end || !text.same(&old)? {
                return Ok(None);
            }
        }
    }
    let mut cursor = 0;
    let mut chunks = Vec::with_capacity(parts.len());
    for (start, (end, text)) in parts {
        if start != cursor {
            return Ok(None);
        }
        chunks.push(text);
        cursor = end;
    }
    Ok((chunks.len() >= 2 && cursor == total).then_some(chunks))
}

#[cfg(feature = "python")]
#[pyfunction]
fn attachment_chunks<'py>(windows: &Dict<'py>, limit: usize) -> PyResult<Option<Vec<Value<'py>>>> {
    let rows = windows.iter().map(|(_, source)| source);
    attachment_segments(rows, limit, PyAnyMethods::len)
}

/// Consume each key once, like Codex request_metadata::pending_outputs.
/// A customer ID must resolve to an active record, never an absent name.
pub fn contact_claims<R: Receipt>(
    data: &R,
    missing: &R,
    by_id: bool,
    mut take: impl FnMut(R) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    let (Some(rows), Some(absent)) = (data.list(), missing.list()) else {
        return Ok(false);
    };
    if by_id && absent.len() != 0 {
        return Ok(false);
    }
    let field = if by_id { "id" } else { "customer_name" };
    for row in rows {
        if !row.is_object() || by_id && !row.yes("is_active")? || !take(row.field(field)?)? {
            return Ok(false);
        }
    }
    for name in absent {
        if !take(name)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
fn contact_coverage<'py>(
    keys: &Value<'py>,
    data: &Value<'py>,
    missing: &Value<'py>,
    by_id: bool,
) -> PyResult<bool> {
    let Ok(keys) = keys.cast::<PyList>() else {
        return Ok(false);
    };
    let pending = PySet::empty(keys.py())?;
    let valid =
        |v: &Value<'_>| v.is_exact_instance_of::<PyString>() || v.is_exact_instance_of::<PyInt>();
    for item in keys {
        if !valid(&item) {
            return Ok(false);
        }
        pending.add(item)?;
    }
    Ok(contact_claims(data, missing, by_id, |id| {
        Ok(valid(&id) && pending.discard(id)?)
    })? && pending.is_empty())
}

fn failure(state: &str) -> bool {
    matches!(
        state,
        "failed"
            | "timed_out"
            | "interrupted"
            | "unknown"
            | "not_started"
            | "not_executed"
            | "cancelled"
            | "rejected"
    )
}

/// Legacy display messages may lack IDs. An explicit mismatch always wins.
pub fn matches<R: Report>(
    row: &R,
    receipt: &R,
    strict: bool,
    consistent: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    let state = row.field("state")?;
    let mode = if strict {
        Binding::Failed
    } else {
        Binding::Display
    };
    Ok(state.string().is_some_and(failure)
        && state.same(&receipt.field("status")?)?
        && bound_ids(row, receipt, mode)?
        && consistent()?)
}

pub fn failed_part<R: Report>(part: &R) -> Result<bool, R::Error> {
    Ok(!part.marked("pending_approval")?
        && !part.marked("committed")?
        && !part.marked("verified")?
        && !part.marked("reconciliation_required")?
        && !part.marked("requires_reconciliation")?
        && !part.yes("success")?
        && !part.yes("ok")?)
}

#[cfg(feature = "python")]
#[pyfunction]
fn matching_read_failure<'py>(
    row: &Dict<'py>,
    receipt: &Dict<'py>,
    steps: &Value<'_>,
    strict: bool,
) -> PyResult<bool> {
    matches(row.as_any(), receipt.as_any(), strict, || {
        consistent(receipt.as_any(), steps)
    })
}
#[cfg(feature = "python")]
fn consistent(receipt: &Value<'_>, steps: &Value<'_>) -> PyResult<bool> {
    for item in envelopes(receipt, steps, true)?.try_iter()? {
        let part = item?.cast_into::<PyDict>()?;
        if !failed_part(part.as_any())? {
            return Ok(false);
        }
        let mut conflict = false;
        crate::outcomes::visit(&part, false, None, |s| conflict |= !failure(s))?;
        if conflict {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Inspect only original failed reads. A later successful write may prove
/// progress during recovery but may never erase an unresolved side effect.
pub fn failed_reads<R: Report, I: IntoIterator<Item = Result<R, R::Error>>>(
    rows: impl Fn() -> Result<I, R::Error>,
    last: impl FnOnce() -> Result<Option<R>, R::Error>,
    recovery: bool,
    mut verify: impl FnMut(&R) -> Result<bool, R::Error>,
    mut consistent: impl FnMut(&R) -> Result<bool, R::Error>,
    mut unknown: impl FnMut(R, bool) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    // Defer expensive verification until a failed attempt and a final
    // completed call could actually prove progress.
    if recovery {
        let Some(last) = last()? else {
            return Ok(false);
        };
        if !last.is_object() || !last.field("state")?.equals("completed")? {
            return Ok(false);
        }
        let mut candidate = false;
        for item in rows()? {
            let row = item?;
            if !row.is_object() {
                return Ok(false);
            }
            if row.field("state")?.equals("failed")? {
                candidate = true;
                break;
            }
        }
        if !candidate {
            return Ok(false);
        }
    }
    let mut failed = false;
    for row in rows()? {
        let row = row?;
        if !row.is_object() {
            return Ok(false);
        }
        let read = row.yes("read_only")?;
        if !read && !recovery {
            return Ok(false);
        }
        if row.text("state", "completed")? && verify(&row)? {
            continue;
        }
        let settled = row.text("state", "failed")?;
        if !read || (recovery && !settled) {
            return Ok(false);
        }
        let Some(receipt) = row.object("receipt")? else {
            return Ok(false);
        };
        if !receipt.no("success")?
            || receipt.marked("needs_user_input")?
            || !matches(&row, &receipt, true, || consistent(&receipt))?
        {
            return Ok(false);
        }
        let report = receipt.field("verification")?;
        if !report.is_null()
            && (!report.is_object()
                || report.marked("accepted")?
                || (row.text("state", "unknown")? && report.no("accepted")?)
                || business_completion(&report)?)
        {
            return Ok(false);
        }
        if unknown(receipt, settled)? {
            return Ok(false);
        }
        failed = true;
    }
    Ok(failed)
}

#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn read_failure_batch(
    rows: &Value<'_>,
    verify: &Value<'_>,
    steps: &Value<'_>,
    recovery: bool,
) -> PyResult<bool> {
    failed_reads(
        || rows.try_iter(),
        || {
            if rows.len()? < 2 {
                Ok(None)
            } else {
                rows.get_item(-1).map(Some)
            }
        },
        recovery,
        |row| verify.call1((row,))?.is_truthy(),
        |receipt| consistent(receipt, steps),
        |receipt, settled| {
            // Ignore only the outer phase. Uncertain nested effects still block publication.
            if settled {
                return unknown_output(&receipt, steps);
            }
            let copy = receipt.cast::<PyDict>()?.copy()?;
            copy.del_item("status")?;
            unknown_output(copy.as_any(), steps)
        },
    )
}

#[cfg(feature = "python")]
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(contact_coverage, m)?)?;
    m.add_function(wrap_pyfunction!(attachment_chunks, m)?)?;
    m.add_function(wrap_pyfunction!(matching_read_failure, m)?)?;
    m.add_function(wrap_pyfunction!(read_failure_batch, m)?)
}
