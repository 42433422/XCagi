//! Like Codex unified_exec/async_watcher.rs, drain the ordered stream before
//! settling a worker. Here an explicit end frame also carries persistence failure.
use crate::context::View;
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict},
};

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
fn poll_interval(retained: bool, guarded: bool) -> f64 {
    match (retained, guarded) {
        (true, _) => 0.2,
        (_, true) => 0.1,
        _ => f64::INFINITY,
    }
}

// As in Codex async_watcher, a done ack alone cannot settle an undrained
// stream. Startup and drain share the original deadline, even across polls.
#[cfg(feature = "python")]
#[pyfunction(signature = (wait, deadline, clock, check=None, *, retained=None))]
fn worker_wait(
    wait: &Bound<'_, PyAny>,
    deadline: f64,
    clock: &Bound<'_, PyAny>,
    check: Option<&Bound<'_, PyAny>>,
    retained: Option<&Bound<'_, PyAny>>,
) -> PyResult<bool> {
    let interval = poll_interval(retained.is_some(), check.is_some());
    let now = || clock.call0()?.extract::<f64>();
    loop {
        check.map(|guard| guard.call0()).transpose()?;
        let timeout = (deadline - now()?).max(0.).min(interval);
        if wait.call1((timeout,))?.is_truthy()? {
            return Ok(true);
        }
        if !interval.is_finite() || now()? >= deadline {
            return Ok(false);
        }
        if let Some(ok) = retained {
            if !ok.call0()?.is_truthy()? {
                return Ok(false);
            }
        }
    }
}

// As in unified_exec, an exit notification can race the final frame. Inspect
// buffered receipts before settling. Only a one-shot worker may close its pipe
// before the sentinel, and neither path reaps the process from this wait.
#[cfg(feature = "python")]
#[pyfunction(signature = (control, process, marker, deadline, *, renew=None, memory_guard=None, retained=None))]
fn worker_acknowledged(
    control: &Bound<'_, PyAny>,
    process: &Bound<'_, PyAny>,
    marker: &Bound<'_, PyAny>,
    mut deadline: f64,
    renew: Option<&Bound<'_, PyAny>>,
    memory_guard: Option<&Bound<'_, PyAny>>,
    retained: Option<&Bound<'_, PyAny>>,
) -> PyResult<(bool, bool)> {
    use pyo3::exceptions::{PyEOFError, PyTimeoutError};
    let py = control.py();
    let wait = py.import("multiprocessing.connection")?.getattr("wait")?;
    let clock = py.import("time")?.getattr("monotonic")?;
    let now = || clock.call0()?.extract::<f64>();
    let sentinel = process.getattr("sentinel")?;
    let guard = || memory_guard.map(|g| g.call_method0("check")).transpose();
    let interval = poll_interval(retained.is_some(), memory_guard.is_some());
    loop {
        if let Some(worker) = retained {
            if worker.getattr("lost")?.is_truthy()? || now()? >= deadline {
                return Err(PyTimeoutError::new_err(
                    "browser worker deadline or lifetime ended",
                ));
            }
        }
        guard()?;
        let timeout = (deadline - now()?).max(0.).min(interval);
        let ready = wait.call1(((control, &sentinel), timeout))?;
        if let Some(worker) = retained {
            worker.call_method0("_check_memory")?;
        }
        if !ready.is_truthy()? && interval.is_finite() && now()? < deadline {
            continue;
        }
        let mut exited = ready.contains(&sentinel)?;
        if !(ready.contains(control)?
            || exited && retained.is_none() && control.call_method0("poll")?.is_truthy()?)
        {
            return Ok((false, exited));
        }
        let frame = match control.call_method1("recv_bytes", (1,)) {
            Err(e) if retained.is_none() && e.is_instance_of::<PyEOFError>(py) => {
                while !exited && now()? < deadline {
                    guard()?;
                    let timeout = (deadline - now()?).clamp(0., 0.1);
                    exited = wait.call1(((&sentinel,), timeout))?.is_truthy()?;
                }
                return Ok((false, exited));
            }
            result => result?,
        };
        if frame.eq(marker)? {
            guard()?;
            return Ok((true, exited));
        }
        deadline = match renew {
            Some(renew) => renew.call1((frame,))?.extract()?,
            None => 0.,
        };
        if deadline == 0. {
            return Ok((false, exited));
        }
    }
}

// As in Codex unified_exec/process_manager, reserve capacity under the
// directory lock. A stale browser generation stays charged until cleanup.
// No process startup, shutdown or waiting occurs inside this section.
#[cfg(feature = "python")]
#[pyfunction]
fn worker_session_admit<'py>(
    workers: &Bound<'py, PyDict>,
    key: &Bound<'py, PyAny>,
    config: &Bound<'py, PyAny>,
    step: &Bound<'py, PyAny>,
    fingerprint: &Bound<'py, PyAny>,
    original: &Bound<'py, PyAny>,
) -> PyResult<&'static str> {
    if let Some(worker) = workers.get_item(key)? {
        if worker
            .getattr(pyo3::intern!(workers.py(), "fingerprint"))?
            .ne(fingerprint)?
        {
            worker.setattr("lost", true)?;
            return Ok("retire");
        }
        return Ok("reuse");
    }
    if original.is_truthy()? {
        return Ok("mcp_session_lost");
    }
    if !config
        .getattr("session_start_tools")?
        .contains(step.getattr("action")?)?
    {
        return Ok("mcp_session_not_started");
    }
    let server = config.getattr("name")?;
    let clean = pyo3::intern!(workers.py(), "clean");
    let (mut local, mut active) = (0usize, 0usize);
    for (entry, row) in workers.iter() {
        if !row.getattr(clean)?.is_true() {
            local += usize::from(entry.get_item(0)?.eq(&server)?);
            active += 1;
        }
    }
    if config.getattr("max_sessions")?.le(local)? || active >= 32 || workers.len() >= 256 {
        return Ok("mcp_session_limit");
    }
    Ok("start")
}

// Publish under the same lock, forwarding cancellation that raced startup.
// Failed cleanup leaves a tombstone so waiters cannot start a replacement.
#[cfg(feature = "python")]
#[pyfunction]
fn worker_session_publish<'py>(
    workers: &Bound<'py, PyDict>,
    key: &Bound<'py, PyAny>,
    reservation: &Bound<'py, PyAny>,
    created: &Bound<'py, PyAny>,
) -> PyResult<()> {
    if !created.is_none() {
        if reservation.getattr("lost")?.is_truthy()? {
            created.setattr("lost", true)?;
        }
        reservation.setattr("worker", created)?;
        workers.set_item(key, created)?;
    } else if reservation.getattr("clean")?.is_true() {
        workers.del_item(key)?;
    }
    reservation.getattr("ready")?.call_method0("set")?;
    Ok(())
}

#[cfg(feature = "python")]
#[pyfunction]
fn worker_session_ready(
    reservation: &Bound<'_, PyAny>,
    original: &Bound<'_, PyAny>,
    deadline: f64,
    clock: &Bound<'_, PyAny>,
) -> PyResult<&'static str> {
    if original.is_truthy()? {
        return Ok("mcp_session_lost");
    }
    let wait = reservation.getattr("ready")?.getattr("wait")?;
    if !worker_wait(&wait, deadline, clock, None, None)? {
        return Ok("mcp_session_busy");
    }
    let worker = reservation.getattr("worker")?;
    if worker.is_none() {
        return Ok(if reservation.getattr("clean")?.is_true() {
            "tool_worker_not_started"
        } else {
            "tool_cleanup_unresolved"
        });
    }
    if clock.call0()?.extract::<f64>()? >= deadline && !worker.getattr("lost")?.is_truthy()? {
        return Ok("mcp_session_busy");
    }
    Ok("")
}

#[cfg(feature = "python")]
native_functions!(pub(super) register; worker_stream_frame, worker_session_id, worker_session_admit, worker_session_publish, worker_session_ready, worker_stream_drain, worker_acknowledged, worker_wait);
