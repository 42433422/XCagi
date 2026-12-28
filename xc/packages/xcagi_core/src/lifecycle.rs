//! Codex thread_history.rs projects starts and completions onto one item.
//! XCAGI additionally binds each phase to its first authenticated receipt.
use crate::{ITEM_ENDS, TURN_ENDS};

pub const PROTOCOL: &str = "xiaox.lifecycle.v1";
pub const METHODS: [&str; 4] = [
    "turn/started",
    "turn/completed",
    "item/started",
    "item/completed",
];
const BAD_ID: &str = "运行事件缺少有效的原生身份";
const BAD_STATUS: &str = "运行事件状态与生命周期不一致";

#[cfg_attr(feature = "python", pyo3::pyfunction(name = "valid_native_identity"))]
pub fn valid_identity(id: &str) -> bool {
    !crate::recovery::blank(id) && id.chars().take(257).count() <= 256
}

/// Live bodies and the immutable SQL projection share a single identity and
/// phase contract. A journal entry never contains the original private body.
#[derive(Debug)]
pub struct Fact<V> {
    pub method: &'static str,
    pub thread: V,
    pub turn: V,
    pub item: Option<V>,
    pub kind: Option<V>,
    pub status: &'static str,
    pub body: Option<V>,
}

pub fn observation<V: crate::context::View>(
    event: &V,
    replay: bool,
) -> Result<Result<Fact<V>, &'static str>, V::Error> {
    let reject = |reason| Ok(Err(reason));
    let name = event.field("method")?;
    let Some(method) = METHODS.into_iter().find(|m| Some(*m) == name.string()) else {
        return reject("不支持的运行生命周期事件");
    };
    let thread = event.field("thread_id")?;
    let turn = event.field("turn_id")?;
    let valid = |value: &V| value.string().is_some_and(valid_identity);
    if !valid(&thread) || !valid(&turn) {
        return reject(BAD_ID);
    }
    let is_item = method.starts_with("item/");
    let mut item = event.field("item_id")?;
    let (body, kind, status) = if replay {
        if !event.field("protocol")?.equals(PROTOCOL)?
            || !event
                .field("receipt_digest")?
                .string()
                .is_some_and(crate::digest_text)
        {
            return reject("新增运行事件缺少原始回执摘要");
        }
        let kind = event.field("item_type")?;
        if !is_item && (!item.is_null() || !kind.is_null()) {
            return reject(BAD_ID);
        }
        (None, kind, Some(event.field("status")?))
    } else {
        let payload = event.get("payload")?;
        if payload.as_ref().is_some_and(|v| !v.is_object()) {
            return reject("运行事件内容无效");
        }
        let payload = payload.unwrap_or_else(|| event.null());
        for (key, id) in [("threadId", &thread), ("turnId", &turn)] {
            if let Some(value) = payload.get(key)? {
                if !value.same(id)? {
                    return reject("运行事件的内外身份不一致");
                }
            }
        }
        let raw = payload.get(if is_item { "item" } else { "turn" })?;
        if raw.as_ref().is_some_and(|v| !v.is_object()) {
            return reject("运行事件的原生记录无效");
        }
        let native = raw.clone().unwrap_or_else(|| event.null());
        let id = native.get("id")?;
        if is_item {
            if !item.truthy()? {
                item = id.clone().unwrap_or_else(|| event.null());
            }
            if !valid(&item) {
                return reject(BAD_ID);
            }
            if let Some(outer) = payload.get("itemId")? {
                if !outer.same(&item)? {
                    return reject("运行事件的条目标识不一致");
                }
            }
        }
        if let Some(id) = id {
            if !id.same(if is_item { &item } else { &turn })? {
                return reject("运行事件的原生记录身份不一致");
            }
        }
        let kind = if is_item {
            native.field("type")?
        } else {
            event.null()
        };
        let status = native.get("status")?;
        (raw, kind, status)
    };
    if is_item && ((replay && !valid(&item)) || !valid(&kind)) {
        return reject(BAD_ID);
    }
    let status = status.as_ref().map(|v| v.string().unwrap_or_default());
    let Some(status) = crate::observation_status(
        kind.string().unwrap_or("turn"),
        method.ends_with("/started"),
        status,
    ) else {
        return reject(BAD_STATUS);
    };
    Ok(Ok(Fact {
        method,
        thread,
        turn,
        item: is_item.then_some(item),
        kind: is_item.then_some(kind),
        status,
        body,
    }))
}

#[test]
fn replay_keeps_item_identity_and_requires_the_original_digest() {
    use serde_json::json;
    let mut event = json!({"method":"item/completed","thread_id":"t","turn_id":"r","item_id":"i","item_type":"agentMessage","status":"completed","receipt_digest":"0".repeat(64),"protocol":PROTOCOL});
    assert!(observation(&&event, true).unwrap().is_ok());
    for key in [
        "receipt_digest",
        "item_id",
        "item_type",
        "status",
        "protocol",
    ] {
        let old = event[key].take();
        assert!(observation(&&event, true).unwrap().is_err());
        event[key] = old;
    }
    event["payload"] = json!({"item":{"type":"agentMessage","id":"i"}});
    let fact = observation(&&event, false).unwrap().unwrap();
    assert_eq!(fact.status, "completed");
    event["payload"]["item"]["status"] = json!(null);
    assert!(observation(&&event, false).unwrap().is_err());
}

/// Called for both live observations and persisted journal replay. The host
/// verifies identity before this decision and applies changes in its SQL CAS.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn receipt_transition(
    started: bool,
    kind: Option<&str>,
    turn: &str,
    current: &str,
    status: &str,
    digest: &str,
    prior: Option<&str>,
) -> &'static str {
    if let Some(first) = prior {
        // An evolving message draft is never evidence of delivery.
        return if first == digest || (started && kind == Some("agentMessage")) {
            "unchanged"
        } else {
            "conflict"
        };
    }
    if started && (ITEM_ENDS.contains(&current) || TURN_ENDS.contains(&turn)) {
        return "unchanged";
    }
    match crate::observation_status(kind.unwrap_or("turn"), started, Some(status)) {
        Some("inProgress") => "running",
        Some(terminal) => terminal,
        None => "conflict",
    }
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::verification::Row;
    use pyo3::{intern, prelude::*, types::PyDict};

    #[pyfunction]
    fn lifecycle_fact<'py>(
        event: &Row<'py>,
        snapshot: &Bound<'py, PyAny>,
    ) -> PyResult<(Row<'py>, Row<'py>)> {
        let py = event.py();
        let row =
            observation(event.as_any(), false)?.map_err(pyo3::exceptions::PyValueError::new_err)?;
        let native = match row.body {
            Some(source) => snapshot.call1((source,))?.cast_into::<PyDict>()?,
            None => PyDict::new(py),
        };
        native.set_item(intern!(py, "id"), row.item.as_ref().unwrap_or(&row.turn))?;
        native.set_item(intern!(py, "status"), row.status)?;
        let fact = crate::memory_graph::object!(py;
            protocol:PROTOCOL, method:row.method, thread_id:row.thread, turn_id:row.turn,
            item_id:row.item, item_type:row.kind, status:row.status);
        if dict_field!(event, "observation_source").eq(intern!(py, "native_snapshot"))? {
            fact.set_item(
                intern!(py, "observation_source"),
                intern!(py, "native_snapshot"),
            )?;
        }
        Ok((fact, native))
    }

    #[pyfunction]
    fn validate_lifecycle_fact(event: &Row<'_>) -> PyResult<()> {
        observation(event.as_any(), true)?.map_err(pyo3::exceptions::PyValueError::new_err)?;
        Ok(())
    }

    /// The host has authenticated this turn. A tool callback may have reached
    /// us before its native turn id, but only the same dispatch can claim it.
    #[pyfunction]
    fn project_native_receipt(
        fact: &Row<'_>,
        turn: &Row<'_>,
        target: &Row<'_>,
        ledger: &Row<'_>,
        attempt: &Row<'_>,
        metadata: &Row<'_>,
    ) -> PyResult<&'static str> {
        let py = fact.py();
        let method = dict_field!(fact, "method");
        let started = method.extract::<&str>()?.ends_with("/started");
        let phase = if started { "started" } else { "completed" };
        let previous = dict_field!(target, "state");
        let seen = dict_field!(target, "seen").cast_into::<PyDict>()?;
        let digest = dict_field!(fact, "receipt_digest");
        let status = dict_field!(fact, "status");
        let prior = seen.get_item(phase)?;
        let state = receipt_transition(
            started,
            fact.as_any()
                .get_item(intern!(py, "item_type"))?
                .extract()?,
            dict_field!(turn, "state").extract()?,
            previous.extract()?,
            status.extract()?,
            digest.extract()?,
            prior.as_ref().map(|v| v.extract()).transpose()?.flatten(),
        );
        if matches!(state, "unchanged" | "conflict") {
            return Ok(state);
        }
        let generation = dict_field!(turn, "generation");
        let host = dict_field!(turn, "host_attempt");
        if !attempt.is_empty() {
            let id = dict_field!(fact, "turn_id");
            attempt.set_item(intern!(py, "turn_id"), &id)?;
            if let Some(calls) = metadata.get_item(intern!(py, "calls"))? {
                let thread = dict_field!(fact, "thread_id");
                for (_, call) in calls.cast::<PyDict>()? {
                    let call = call.cast_into::<PyDict>()?;
                    if !dict_field!(&call, "turn_id").is_truthy()?
                        && dict_field!(&call, "generation").eq(&generation)?
                        && dict_field!(&call, "host_attempt").eq(&host)?
                        && dict_field!(&call, "thread_id").eq(&thread)?
                    {
                        call.set_item(intern!(py, "turn_id"), &id)?;
                    }
                }
            }
        }
        target.set_item(intern!(py, "state"), state)?;
        target.set_item(intern!(py, "native_status"), status)?;
        seen.set_item(phase, digest)?;
        if target.is(turn) && matches!(state, "failed" | "interrupted") {
            // Derived interruption must never fabricate a native item receipt.
            for (_, item) in dict_field!(turn, "items").cast::<PyDict>()? {
                if item.get_item(intern!(py, "state"))?.eq("running")? {
                    item.set_item(intern!(py, "state"), "interrupted")?;
                }
            }
        } else if dict_field!(turn, "state").eq("unknown")? {
            turn.set_item(intern!(py, "state"), "running")?;
        }
        let sequence = ledger.as_any().get_item(intern!(py, "sequence"))?.add(1)?;
        ledger.set_item(intern!(py, "sequence"), &sequence)?;
        fact.set_item(intern!(py, "sequence"), sequence)?;
        fact.set_item(intern!(py, "previous_status"), previous)?;
        fact.set_item(intern!(py, "next_status"), state)?;
        fact.set_item(intern!(py, "generation"), generation)?;
        fact.set_item(intern!(py, "host_attempt"), host)?;
        Ok(state)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(valid_identity, m)?)?;
        m.add("LIFECYCLE_PROTOCOL", PROTOCOL)?;
        m.add(
            "MODEL_TERMINAL_STATES",
            pyo3::types::PyFrozenSet::new(m.py(), MODEL_TERMINAL_STATES)?,
        )?;
        m.add(
            "LIFECYCLE_METHODS",
            pyo3::types::PyFrozenSet::new(m.py(), METHODS)?,
        )?;
        m.add_function(wrap_pyfunction!(lifecycle_fact, m)?)?;
        m.add_function(wrap_pyfunction!(validate_lifecycle_fact, m)?)?;
        m.add_function(wrap_pyfunction!(receipt_transition, m)?)?;
        m.add_function(wrap_pyfunction!(project_native_receipt, m)?)
    }
}

/// A terminal provider observation is final. A later accounting receipt may
/// complete its ledger, but it cannot describe another execution.
#[derive(Debug, PartialEq)]
pub enum Observation {
    Keep,
    VerifySettlement,
    Advance,
}

pub const MODEL_TERMINAL_STATES: [&str; 3] = ["completed", "failed", "cancelled"];

pub(crate) fn terminal_model_state(s: &str) -> bool {
    MODEL_TERMINAL_STATES.contains(&s)
}

pub fn model_observation(before: &str, after: &str) -> Observation {
    use terminal_model_state as terminal;
    match (before, after) {
        (a, b) if terminal(a) && terminal(b) => Observation::VerifySettlement,
        (a, _) if terminal(a) => Observation::Keep,
        ("unknown", b) if !terminal(b) => Observation::Keep,
        ("running", "pending") => Observation::Keep,
        _ => Observation::Advance,
    }
}

#[test]
fn durable_model_calls_do_not_reopen() {
    use Observation::*;
    for state in ["completed", "failed", "cancelled"] {
        assert_eq!(model_observation(state, "pending"), Keep);
        assert_eq!(model_observation(state, "completed"), VerifySettlement);
        assert_eq!(model_observation("unknown", state), Advance);
    }
    assert_eq!(model_observation("unknown", "running"), Keep);
    assert_eq!(model_observation("running", "pending"), Keep);
}
