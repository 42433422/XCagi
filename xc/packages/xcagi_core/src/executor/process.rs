//! Like Codex unified_exec/async_watcher.rs, drain the ordered stream before
//! settling a worker. Here an explicit end frame also carries persistence failure.
use crate::context::View;
#[cfg(feature = "python")]
use pyo3::{prelude::*, types::PyBool};

pub fn stream_frame<V: View>(
    frame: &V,
    boolean: impl FnOnce(&V) -> bool,
) -> Result<Option<(&'static str, V)>, V::Error> {
    let value = frame.field("value")?;
    let kind = match frame.field("kind")?.string() {
        Some("note") if value.is_string() => "note",
        Some("delta") if value.is_string() => "delta",
        Some("tool") if value.is_object() => "tool",
        Some("end") if boolean(&value) => "end",
        _ => return Ok(None),
    };
    Ok(Some((kind, value)))
}

// Both the parent and isolated MCP worker must see the same generation.
// An empty id permits startup. Conflicting ids never permit replacement.
pub fn session_id<V: View>(
    outputs: impl IntoIterator<Item = V>,
    server: &V,
    mut id: V,
) -> Result<Option<V>, V::Error> {
    for row in outputs {
        let session = row.field("session_id")?;
        if session.is_string() && session.truthy()? && row.field("server")?.same(server)? {
            if id.truthy()? && !id.same(&session)? {
                return Ok(None);
            }
            id = session;
        }
    }
    Ok(Some(id))
}

#[cfg(feature = "python")]
#[pyfunction]
fn worker_stream_frame<'py>(
    frame: &Bound<'py, PyAny>,
) -> PyResult<(&'static str, Bound<'py, PyAny>)> {
    stream_frame(frame, |v| v.is_instance_of::<PyBool>())?
        .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("invalid tool stream event"))
}

// A stopped relay may have been blocked in recv. Never publish after that
// stop, but preserve a terminal persistence failure already on the wire.
#[cfg(feature = "python")]
#[pyfunction]
fn worker_stream_drain(
    recv: &Bound<'_, PyAny>,
    limit: usize,
    decode: &Bound<'_, PyAny>,
    stopped: &Bound<'_, PyAny>,
    lifetime: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let note = lifetime.getattr("publish_note")?;
    let delta = lifetime.getattr("publish_delta")?;
    let tool = lifetime.getattr("publish_tool_record")?;
    while !stopped.call0()?.is_truthy()? {
        let frame = decode.call1((recv.call1((limit,))?,))?;
        let (kind, value) = worker_stream_frame(&frame)?;
        let publish = match kind {
            "note" => &note,
            "delta" => &delta,
            "tool" => &tool,
            _ => return value.extract(),
        };
        if !stopped.call0()?.is_truthy()? {
            publish.call1((value,))?;
        }
    }
    Ok(false)
}

#[cfg(feature = "python")]
#[pyfunction]
fn worker_session_id<'py>(
    outputs: Vec<Bound<'py, PyAny>>,
    server: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    session_id(
        outputs,
        server,
        pyo3::intern!(server.py(), "").clone().into_any(),
    )
}

#[cfg(feature = "python")]
native_functions!(pub(super) register; worker_stream_frame, worker_session_id, worker_stream_drain);
