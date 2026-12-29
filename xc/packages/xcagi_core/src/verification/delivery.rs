//! Codex agent/control/delivery.rs separates author and recipient. For an
//! external reply, XCAGI also requires the approved task and original message.
use super::Report;

pub fn original<R: Report>(mut output: R, request: &str) -> Result<Option<R>, R::Error> {
    for _ in 0..8 {
        if let Some(data) = output.object("data")? {
            if let Some(row) = data.object("delivery_receipt")? {
                // Never skip a conflicting receipt to accept an inner one.
                return Ok(row.text("request_id", request)?.then_some(row));
            }
        }
        let Some(next) = output.object("reconciliation_evidence")? else {
            break;
        };
        output = next;
    }
    Ok(None)
}

fn matches<R: Report>(row: &R, expected: &R, fields: &[&'static str]) -> Result<bool, R::Error> {
    for &key in fields {
        let value = expected.field(key)?;
        let actual = row.field(key)?;
        if value.is_null() || actual.integer() != value.integer() || !actual.same(&value)? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn bound<R: Report>(row: &R, origin: &R) -> Result<bool, R::Error> {
    let keys = ["task_id", "approval_id"];
    Ok(origin.is_object()
        && origin.observed_size()? == keys.len()
        && origin.nonempty(&keys)?
        && matches(row, origin, &keys)?)
}

pub fn check<R: Report>(
    row: &R,
    request: &str,
    claim: &R,
    origin: &R,
) -> Result<&'static str, R::Error> {
    if !row.text("request_id", request)? {
        return Ok("receipt_unavailable");
    }
    let status = row.field("status")?;
    if matches!(status.string(), Some("failed" | "cancelled" | "rejected"))
        || row.text("provider_state", "failed")?
    {
        return Ok("failed");
    }
    if !matches!(status.string(), Some("accepted" | "delivered")) || !row.yes("persisted")? {
        return Ok("confirmation_pending");
    }
    let ids = ["message_id", "provider_message_id"];
    for key in ids {
        let id = row.field(key)?;
        if !(id.is_string() || id.integer()) || !id.truthy()? {
            return Ok("confirmation_pending");
        }
    }
    if !origin.is_null() && !bound(row, origin)? {
        return Ok("origin_mismatch");
    }
    for key in ids {
        if claim.marked(key)? && !matches(row, claim, &[key])? {
            return Ok("identity_mismatch");
        }
    }
    Ok("")
}

pub fn reply<R: Report>(
    row: &R,
    request: &str,
    origin: &R,
    owner: &R,
    original: &R,
    incoming: &str,
) -> Result<bool, R::Error> {
    let text = row.field("content")?;
    Ok(bound(row, origin)?
        && row.text("source", "chatwoot_api")?
        && row.text("direction", "inbound")?
        && row.text("channel_type", "chatwoot")?
        && row.text("request_id", request)?
        && row.text("provider_message_id", incoming)?
        && original.marked("provider_message_id")?
        && row
            .field("reply_to_provider_message_id")?
            .same(&original.field("provider_message_id")?)?
        && matches(row, owner, &["contact_id", "provider_contact_id"])?
        && text.string().is_some_and(|s| {
            (1..=8000).contains(
                &s.trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
                    .chars()
                    .count(),
            )
        }))
}

#[cfg(feature = "python")]
pub(super) mod host {
    use pyo3::prelude::*;
    type V<'p> = Bound<'p, PyAny>;
    #[pyfunction]
    fn delivery_claim<'p>(row: V<'p>, request: &str) -> PyResult<Option<V<'p>>> {
        super::original(row, request)
    }
    #[pyfunction]
    fn delivery_check<'p>(
        row: &V<'p>,
        request: &str,
        claim: &V<'p>,
        origin: &V<'p>,
    ) -> PyResult<&'static str> {
        super::check(row, request, claim, origin)
    }
    #[pyfunction]
    fn delivery_reply<'p>(
        row: &V<'p>,
        request: &str,
        origin: &V<'p>,
        owner: &V<'p>,
        original: &V<'p>,
        incoming: &str,
    ) -> PyResult<bool> {
        super::reply(row, request, origin, owner, original, incoming)
    }
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(delivery_claim, m)?)?;
        m.add_function(wrap_pyfunction!(delivery_check, m)?)?;
        m.add_function(wrap_pyfunction!(delivery_reply, m)?)
    }
}
