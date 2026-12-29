//! Apply the same attachment identity bounds at admission and on replay.
//! XCAGI counts characters in upload IDs but bytes in inline payloads.
use crate::{context::View, verification::Report};

pub const MAX_UPLOADS: usize = 16;
pub const MAX_ATTACHMENT_BYTES: usize = 16 * 1024 * 1024;

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn upload_read_limit(suffix: &str, size: i64, inline: Option<usize>) -> Option<usize> {
    match inline {
        None => Some(MAX_ATTACHMENT_BYTES),
        Some(left)
            if matches!(suffix, ".csv" | ".docx")
                && usize::try_from(size).is_ok_and(|n| n <= left) =>
        {
            Some(left)
        }
        _ => None,
    }
}

fn valid(value: &impl View, limit: usize) -> Option<&str> {
    value
        .string()
        .filter(|s| !s.is_empty() && s.chars().nth(limit).is_none())
}

pub fn selection(values: &impl View) -> bool {
    let Some(mut ids) = values.list() else {
        return false;
    };
    if !(1..=MAX_UPLOADS).contains(&ids.len()) {
        return false;
    }
    let mut seen = std::collections::HashSet::with_capacity(ids.len());
    ids.all(|id| valid(&id, 80).is_some_and(|s| seen.insert(s.to_owned())))
}

pub type Upload<V> = (V, V, V);

pub fn records<V: Report>(items: &V, goals: bool) -> Result<Vec<Upload<V>>, V::Error> {
    let mut result = Vec::new();
    let Some(rows) = items.list() else {
        return Ok(result);
    };
    if !goals && rows.len() > MAX_UPLOADS {
        return Ok(result);
    }
    for row in rows {
        if !row.text("source", "owned_elt_upload")? {
            continue;
        }
        let meta = row.field("metadata")?;
        let id = meta.field("upload_id")?;
        if valid(&id, 80).is_none() || !meta.digest("sha256")? {
            continue;
        }
        let value = if goals {
            let source = row.field("goal_source")?;
            let coverage = source.field("coverage")?;
            let text = source.field("text")?;
            if !coverage.no("truncated")?
                || coverage.text("method", "ocr_unverified")?
                || !text.nonblank()?
            {
                continue;
            }
            text
        } else {
            let name = row.field("name")?;
            if valid(&name, 255).is_none() {
                continue;
            }
            name
        };
        result.push((id, meta.field("sha256")?, value));
    }
    Ok(result)
}
