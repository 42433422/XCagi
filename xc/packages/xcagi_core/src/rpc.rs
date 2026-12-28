//! Match replies by request ID as in Codex app-server-client/src/remote.rs.
//! Each XCAGI process has just one active turn or compaction. Subscribe before
//! writing the request, so even events preceding its acknowledgement survive.
use crate::wire;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    sync::mpsc::{channel, Receiver, Sender},
};

#[derive(Debug, PartialEq, Eq)]
pub enum RouteError {
    Closed,
    AlreadySubscribed,
    Invalid,
}

/// None is a rejected frame. A disconnected channel means process shutdown.
pub type Inbox<T> = Receiver<Option<T>>;

/// Native and embedded callers own their buffers. No JSON re-encoding or
/// extra frame copy is required when forwarding a validated notification.
pub struct Router<T = Vec<u8>> {
    serial: u64,
    pending: HashMap<u64, (String, Sender<Option<T>>)>,
    active: Option<Sender<Option<T>>>,
    closed: bool,
}

impl<T> Default for Router<T> {
    fn default() -> Self {
        Self {
            serial: 0,
            pending: Default::default(),
            active: None,
            closed: false,
        }
    }
}

impl<T> Router<T> {
    pub fn reserve(&mut self, method: String) -> Result<(u64, Inbox<T>), RouteError> {
        if self.closed {
            return Err(RouteError::Closed);
        }
        self.serial += 1;
        let (tx, rx) = channel();
        self.pending.insert(self.serial, (method, tx));
        Ok((self.serial, rx))
    }

    pub fn subscribe(&mut self) -> Result<Inbox<T>, RouteError> {
        if self.closed {
            return Err(RouteError::Closed);
        }
        if self.active.is_some() {
            return Err(RouteError::AlreadySubscribed);
        }
        let (tx, rx) = channel();
        self.active = Some(tx);
        Ok(rx)
    }

    pub fn unsubscribe(&mut self) {
        self.active = None;
    }

    // Dropping senders wakes all blocked callers, after any queued terminal.
    pub fn close(&mut self) {
        self.closed = true;
        self.pending.clear();
        self.unsubscribe();
    }

    pub fn route(&mut self, line: T) -> Result<Option<String>, RouteError>
    where
        T: AsRef<[u8]>,
    {
        self.route_frame(line, AsRef::as_ref, std::convert::identity)
    }

    // Move only accepted frames into the queue. For Python bytes this retains
    // the original pointer without a per-message buffer adapter or a copy.
    fn route_frame<F>(
        &mut self,
        line: F,
        bytes: impl FnOnce(&F) -> &[u8],
        own: impl FnOnce(F) -> T,
    ) -> Result<Option<String>, RouteError> {
        if self.closed {
            return Err(RouteError::Closed);
        }
        let invalid = || RouteError::Invalid;
        let msg: Value = serde_json::from_slice(bytes(&line)).map_err(|_| invalid())?;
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
                let _ = events.send(valid.then(|| own(line)));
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
            let _ = reply.send(ok.then(|| own(line)));
        }
        Ok(None)
    }
}

#[cfg(feature = "python")]
pub(crate) use python::RuntimeRouter;

#[cfg(feature = "python")]
mod python {
    use super::{RouteError, Router};
    use pyo3::{
        exceptions::{PyConnectionError, PyValueError},
        prelude::*,
        types::PyBytes,
    };
    use std::sync::Mutex;

    impl From<RouteError> for PyErr {
        fn from(err: RouteError) -> Self {
            match err {
                RouteError::Closed => PyConnectionError::new_err("XCAGI runtime connection closed"),
                RouteError::AlreadySubscribed => {
                    PyValueError::new_err("Runtime already subscribed")
                }
                RouteError::Invalid => PyValueError::new_err("Invalid runtime frame"),
            }
        }
    }

    #[pyclass(module = "xcagi_core")]
    struct Inbox(Mutex<super::Inbox<Py<PyBytes>>>);

    #[pymethods]
    impl Inbox {
        fn receive(&self, py: Python<'_>) -> PyResult<Py<PyBytes>> {
            py.detach(|| self.0.lock().unwrap().recv())
                .map_err(|_| RouteError::Closed)?
                .ok_or_else(|| {
                    PyValueError::new_err("Runtime rejected request or returned invalid data")
                })
        }
    }

    #[pyclass(module = "xcagi_core")]
    pub(crate) struct RuntimeRouter(Router<Py<PyBytes>>);

    #[pymethods]
    impl RuntimeRouter {
        #[new]
        fn new() -> Self {
            Self(Router::default())
        }

        fn reserve(&mut self, method: String) -> PyResult<(u64, Inbox)> {
            let (id, inbox) = self.0.reserve(method)?;
            Ok((id, Inbox(Mutex::new(inbox))))
        }
        fn subscribe(&mut self) -> PyResult<Inbox> {
            Ok(Inbox(Mutex::new(self.0.subscribe()?)))
        }
        fn unsubscribe(&mut self) {
            self.0.unsubscribe()
        }
        fn close(&mut self) {
            self.0.close()
        }
        fn route(&mut self, line: Bound<'_, PyBytes>) -> PyResult<Option<String>> {
            Ok(self.0.route_frame(line, |v| v.as_bytes(), Bound::unbind)?)
        }
    }
}

#[test]
fn original_request_and_terminal_survive_reordering() {
    let mut router = Router::<Vec<u8>>::default();
    let events = router.subscribe().unwrap();
    assert!(matches!(
        router.subscribe(),
        Err(RouteError::AlreadySubscribed)
    ));
    let (id, reply) = router.reserve("turn/interrupt".into()).unwrap();
    let (_, waiting) = router.reserve("thread/read".into()).unwrap();
    let frame =
        br#"{"method":"item/agentMessage/delta","params":{"delta":"a","itemId":"i"}}"#.to_vec();
    router.route(frame.clone()).unwrap();
    let response = json!({"id": id,"result":{}}).to_string().into_bytes();
    router.route(response.clone()).unwrap();
    router.route(response.clone()).unwrap();
    router.close();
    assert_eq!(events.try_recv().unwrap(), Some(frame));
    assert_eq!(reply.try_recv().unwrap(), Some(response));
    assert!(waiting.recv().is_err());
    assert_eq!(router.route(vec![]), Err(RouteError::Closed));
}
