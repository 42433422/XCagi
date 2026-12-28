//! Match replies by request ID as in Codex app-server-client/src/remote.rs.
//! Each XCAGI process has just one active turn or compaction. Subscribe before
//! writing the request, so even events preceding its acknowledgement survive.
use crate::wire;
use pyo3::{
    exceptions::{PyConnectionError, PyValueError},
    prelude::*,
    types::PyBytes,
};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    sync::{
        mpsc::{channel, Receiver, Sender},
        Mutex,
    },
};

type Frame = Option<Py<PyBytes>>;
#[pyclass(module = "xcagi_core")]
struct Inbox(Mutex<Receiver<Frame>>);

fn closed() -> PyErr {
    PyConnectionError::new_err("XCAGI runtime connection closed")
}

#[pymethods]
impl Inbox {
    fn receive(&self, py: Python<'_>) -> PyResult<Py<PyBytes>> {
        py.detach(|| self.0.lock().unwrap().recv())
            .map_err(|_| closed())?
            .ok_or_else(|| {
                PyValueError::new_err("Runtime rejected request or returned invalid data")
            })
    }
}

#[pyclass(module = "xcagi_core")]
#[derive(Default)]
pub struct RuntimeRouter {
    serial: u64,
    pending: HashMap<u64, (String, Sender<Frame>)>,
    active: Option<Sender<Frame>>,
    closed: bool,
}

#[pymethods]
impl RuntimeRouter {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn reserve(&mut self, method: String) -> PyResult<(u64, Inbox)> {
        if self.closed {
            return Err(closed());
        }
        self.serial += 1;
        let (tx, rx) = channel();
        self.pending.insert(self.serial, (method, tx));
        Ok((self.serial, Inbox(Mutex::new(rx))))
    }

    fn subscribe(&mut self) -> PyResult<Inbox> {
        if self.closed {
            return Err(closed());
        }
        if self.active.is_some() {
            return Err(PyValueError::new_err("Runtime already subscribed"));
        }
        let (tx, rx) = channel();
        self.active = Some(tx);
        Ok(Inbox(Mutex::new(rx)))
    }

    fn unsubscribe(&mut self) {
        self.active = None;
    }

    // Dropping senders wakes all blocked callers, after any queued terminal.
    fn close(&mut self) {
        self.closed = true;
        self.pending.clear();
        self.unsubscribe();
    }

    fn route(&mut self, line: Bound<'_, PyBytes>) -> PyResult<Option<String>> {
        if self.closed {
            return Err(closed());
        }
        let invalid = || PyValueError::new_err("Invalid runtime frame");
        let msg: Value = serde_json::from_slice(line.as_bytes()).map_err(|_| invalid())?;
        let msg = msg.as_object().ok_or_else(invalid)?;
        let id = msg.get("id");
        if let Some(method) = msg.get("method") {
            let method = method.as_str().ok_or_else(invalid)?;
            if let Some(id) = id {
                return Ok(Some(
                    json!({"id": id, "result": wire::denial(method)}).to_string(),
                ));
            }
            if let Some(events) = &self.active {
                let p = msg.get("params").unwrap_or(&Value::Null);
                let valid = match method {
                    "turn/started" | "turn/completed" => wire::turn(&p["turn"]),
                    "item/started" | "item/completed" => wire::item(&p["item"]),
                    "item/agentMessage/delta" => p["delta"].is_string() && p["itemId"].is_string(),
                    _ if !p["turnId"].is_string() && !p["turn"]["id"].is_string() => {
                        return Ok(None)
                    }
                    _ => true,
                };
                let _ = events.send(valid.then(|| line.unbind()));
            }
        } else if let Some((method, reply)) = id
            .and_then(Value::as_u64)
            .and_then(|i| self.pending.remove(&i))
        {
            // Never echo a peer's error text into the host log.
            let ok = !msg.contains_key("error")
                && msg
                    .get("result")
                    .is_some_and(|v| wire::validate(&method, v));
            let _ = reply.send(ok.then(|| line.unbind()));
        }
        Ok(None)
    }
}
