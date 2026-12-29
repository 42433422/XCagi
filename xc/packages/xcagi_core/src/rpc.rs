//! Match replies by request ID as in Codex app-server-client/src/remote.rs.
//! Each XCAGI process has just one active turn or compaction. Subscribe before
//! writing the request, so even events preceding its acknowledgement survive.
use crate::wire;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    io::{self, BufRead, BufReader, Write},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{channel, Receiver, Sender},
        Arc, Condvar, Mutex,
    },
    thread,
    time::{Duration, Instant},
};

#[derive(Debug, PartialEq, Eq)]
pub enum RouteError {
    Closed,
    AlreadySubscribed,
    Invalid,
}

/// None is a rejected frame. A disconnected channel means process shutdown.
pub type Inbox<T> = Receiver<Option<T>>;
pub type ThreadOpen = Result<String, (&'static str, &'static str)>;

// App-server v2 ThreadReadResponse. Preserve the original item bodies, including
// business identifiers too large for a JSON number round trip through f64.
#[derive(Debug, PartialEq)]
pub enum TurnRead {
    Missing,
    Foreign,
    Retry(std::time::Duration),
    Terminal(String),
}

fn original_turn(bytes: &[u8], thread: &str, turn: &str, attempt: usize) -> io::Result<TurnRead> {
    use serde::Deserialize;
    #[derive(Deserialize)]
    struct Reply<'a> {
        #[serde(borrow)]
        result: ResultRow<'a>,
    }
    #[derive(Deserialize)]
    struct ResultRow<'a> {
        #[serde(borrow)]
        thread: Snapshot<'a>,
    }
    #[derive(Deserialize)]
    struct Snapshot<'a> {
        id: String,
        #[serde(borrow)]
        turns: Vec<&'a serde_json::value::RawValue>,
    }
    #[derive(Deserialize)]
    struct Header {
        id: String,
        status: String,
    }

    let snapshot = serde_json::from_slice::<Reply>(bytes)?.result.thread;
    if snapshot.id != thread {
        return Ok(TurnRead::Foreign);
    }
    let mut found = TurnRead::Missing;
    for row in snapshot.turns {
        let header: Header = serde_json::from_str(row.get())?;
        if header.id != turn {
            continue;
        }
        if found != TurnRead::Missing {
            return Ok(TurnRead::Missing);
        }
        found = match header.status.as_str() {
            "inProgress" => match [200, 500].get(attempt) {
                Some(ms) => TurnRead::Retry(std::time::Duration::from_millis(*ms)),
                None => return Ok(TurnRead::Missing),
            },
            s if crate::TURN_ENDS.contains(&s) => TurnRead::Terminal(row.get().to_owned()),
            _ => return Ok(TurnRead::Missing),
        };
    }
    Ok(found)
}

#[test]
fn terminal_lookup_preserves_original_output_and_never_guesses() {
    let done = r#"{"id":"a","status":"completed","items":[{"n":92233720368547758081234}]}"#;
    let live = r#"{"id":"a","status":"inProgress"}"#;
    let result = |id: &str, rows: &str, n| {
        let wire = format!(r#"{{"result":{{"thread":{{"id":"{id}","turns":[{rows}]}}}}}}"#);
        original_turn(wire.as_bytes(), "t", "a", n).unwrap()
    };
    assert_eq!(result("other", done, 0), TurnRead::Foreign);
    assert_eq!(result("t", &format!("{done},{live}"), 0), TurnRead::Missing);
    assert_eq!(result("t", &format!("{live},{done}"), 0), TurnRead::Missing);
    assert_eq!(result("t", "", 0), TurnRead::Missing);
    assert_eq!(
        result("t", live, 0),
        TurnRead::Retry(std::time::Duration::from_millis(200))
    );
    assert_eq!(result("t", live, 2), TurnRead::Missing);
    assert_eq!(result("t", done, 1), TurnRead::Terminal(done.to_owned()));
}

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
        if self.closed {
            return Err(RouteError::Closed);
        }
        let invalid = || RouteError::Invalid;
        let msg: Value = serde_json::from_slice(line.as_ref()).map_err(|_| invalid())?;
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
                let _ = events.send(valid.then_some(line));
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
            let _ = reply.send(ok.then_some(line));
        }
        Ok(None)
    }
}

/// A single reader delivers both responses and notifications. Never hold the
/// routing lock across pipe IO: a blocked child must not delay cancellation.
#[derive(Default)]
pub struct Client {
    router: Mutex<Router>,
    input: Mutex<Option<ChildStdin>>,
    failed: AtomicBool,
}

impl Client {
    /// A private session before exec, matching Codex daemon pid_start.rs.
    /// The host passes only scoped runtime variables, never inherited state.
    #[cfg(unix)]
    pub fn launch(
        binary: &std::path::Path,
        cwd: &std::path::Path,
        env: HashMap<String, String>,
    ) -> io::Result<(Arc<Self>, Child)> {
        if !binary.is_absolute() || !cwd.is_absolute() {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let mut command = Command::new(binary);
        command
            .current_dir(cwd)
            .env_clear()
            .envs(env)
            .args(["app-server", "--listen", "stdio://"]);
        crate::workspace::process::private_session(&mut command, false);
        Self::spawn(&mut command)
    }

    pub fn spawn(command: &mut Command) -> io::Result<(Arc<Self>, Child)> {
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        let client = Arc::new(Self {
            input: Mutex::new(child.stdin.take()),
            ..Self::default()
        });
        let mut stderr = child.stderr.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        let reader = client.clone();
        // Detached drains may outlive the leader when an unrelated descendant
        // inherits a pipe. Closing the router wakes waiters independently of EOF.
        let launch = || -> io::Result<()> {
            thread::Builder::new()
                .name("xcagi-stderr".into())
                .spawn(move || {
                    let _ = io::copy(&mut stderr, &mut io::sink());
                })?;
            thread::Builder::new()
                .name("xcagi-rpc".into())
                .spawn(move || {
                    if reader.pump(BufReader::new(stdout)).is_err() {
                        reader.failed.store(true, Ordering::Release);
                    }
                    reader.close();
                })?;
            Ok(())
        };
        if let Err(err) = launch() {
            let _ = child.kill();
            let _ = child.wait();
            return Err(err);
        }
        Ok((client, child))
    }

    fn pump(&self, mut stream: impl BufRead) -> io::Result<()> {
        loop {
            let mut line = Vec::new();
            if stream.read_until(b'\n', &mut line)? == 0 {
                return Ok(());
            }
            let reply = self.router.lock().unwrap().route(line);
            match reply {
                Ok(Some(msg)) => self.write(msg)?,
                Ok(None) => (),
                Err(RouteError::Closed) => return Ok(()),
                Err(_) => return Err(io::ErrorKind::InvalidData.into()),
            }
        }
    }
    pub fn subscribe(&self) -> Result<Inbox<Vec<u8>>, RouteError> {
        self.router.lock().unwrap().subscribe()
    }
    pub fn unsubscribe(&self) {
        self.router.lock().unwrap().unsubscribe()
    }
    pub fn close(&self) -> bool {
        self.router.lock().unwrap().close();
        if let Ok(mut input) = self.input.try_lock() {
            input.take();
        }
        self.failed.load(Ordering::Acquire)
    }
    fn write(&self, mut msg: String) -> io::Result<()> {
        let mut guard = self.input.lock().unwrap();
        let stdin = guard.as_mut().ok_or(io::ErrorKind::BrokenPipe)?;
        if self.router.lock().unwrap().closed {
            return Err(io::ErrorKind::BrokenPipe.into());
        }
        msg.push('\n');
        stdin.write_all(msg.as_bytes())
    }
    /// The same reply validation and connection shutdown wake both host and
    /// native callers. The owner closes the client on deadline or cancellation.
    fn reply(&self, method: &str, params: Value) -> io::Result<Vec<u8>> {
        self.request(method, &params.to_string())?
            .recv()
            .map_err(|_| io::ErrorKind::ConnectionAborted)?
            .ok_or_else(|| io::ErrorKind::InvalidData.into())
    }
    pub fn terminal_read(self: &Arc<Self>, budget: Duration) -> TerminalRead {
        TerminalRead {
            client: Arc::clone(self),
            deadline: Instant::now() + budget.min(Duration::from_secs(5)),
            state: Mutex::new(ReadState::Ready),
            changed: Condvar::new(),
        }
    }
    pub fn call(&self, method: &str, params: Value) -> io::Result<Value> {
        let data = self.reply(method, params)?;
        let mut envelope: Value = serde_json::from_slice(&data)?;
        Ok(envelope["result"].take())
    }

    pub fn handshake(&self, workspace: bool) -> io::Result<bool> {
        // Codex token_usage_replay.rs emits the prior turn's display snapshot
        // after resume ACK. XCAGI meters the original model gateway receipt.
        let reply = self.call(
            "initialize",
            json!({
                "clientInfo":{"name":"xcmax_runtime","title":"XCAGI","version":wire::PROTOCOL},
                "capabilities":{"experimentalApi":workspace,
                    "optOutNotificationMethods":["thread/tokenUsage/updated"]}
            }),
        )?;
        self.initialized()?;
        let version = reply["serverInfo"]["version"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| {
                reply["userAgent"]
                    .as_str()
                    .unwrap_or_default()
                    .rsplit('/')
                    .next()
                    .unwrap_or_default()
            });
        Ok(version.split_whitespace().next() == Some(wire::PROTOCOL))
    }

    /// A host can publish a binding only after any history injection succeeds.
    /// Read it before sending a resume and verify the peer's identity afterwards.
    pub fn open_thread(
        &self,
        policy: &wire::ThreadPolicy<'_>,
        binding: (&str, &std::path::Path),
        instructions: Option<&str>,
        resume: Option<&str>,
    ) -> io::Result<ThreadOpen> {
        let (scope, path) = binding;
        if let Some(id) = resume {
            let expected = json!(wire::thread_binding(
                scope,
                id,
                policy.model,
                policy.workspace
            ));
            let saved = std::fs::read(path)
                .ok()
                .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok());
            if id.trim().is_empty() || saved.as_ref() != Some(&expected) {
                return Ok(Err((
                    "xiaox_scope_mismatch",
                    "Thread is not bound to this runtime scope",
                )));
            }
        } else if path.try_exists()? {
            return Ok(Err((
                "xiaox_resume_required",
                "Existing runtime scope must be resumed",
            )));
        }
        let (method, params) = policy.request(instructions, resume);
        let reply = self.call(method, params)?;
        Ok(match policy.thread_id(&reply) {
            Some(id) if !id.trim().is_empty() => {
                if resume.is_some_and(|original| original != id) {
                    Err((
                        "xiaox_scope_mismatch",
                        "Runtime returned a different thread",
                    ))
                } else {
                    Ok(id.to_owned())
                }
            }
            _ => Err((
                "xiaox_policy_mismatch",
                "Runtime did not retain the scoped policy",
            )),
        })
    }
    pub fn initialized(&self) -> io::Result<()> {
        self.write(r#"{"method":"initialized"}"#.into())
    }
    /// Validate exactly one JSON value without rounding numbers from the host.
    pub fn request(&self, method: &str, params: &str) -> io::Result<Inbox<Vec<u8>>> {
        Ok(self.send_request(method, params)?.1)
    }
    fn send_request(&self, method: &str, params: &str) -> io::Result<(u64, Inbox<Vec<u8>>)> {
        if params.contains(['\r', '\n']) {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let params: &serde_json::value::RawValue = serde_json::from_str(params)?;
        let (id, rx) = self
            .router
            .lock()
            .unwrap()
            .reserve(method.to_owned())
            .map_err(|_| io::ErrorKind::NotConnected)?;
        let method = serde_json::to_string(method)?;
        if let Err(err) = self.write(format!(
            r#"{{"id":{id},"method":{method},"params":{params}}}"#
        )) {
            self.close();
            return Err(err);
        }
        Ok((id, rx))
    }
}

#[derive(PartialEq)]
enum ReadState {
    Ready,
    Waiting,
    Sent(u64),
    Closed,
}

/// The optional snapshot belongs to exactly one turn. Closing its waiter must
/// never interrupt another RPC or cause the owner to replay the original task.
#[cfg_attr(feature = "python", pyo3::pyclass(module = "xcagi_core", frozen))]
pub struct TerminalRead {
    client: Arc<Client>,
    deadline: Instant,
    state: Mutex<ReadState>,
    changed: Condvar,
}

impl TerminalRead {
    pub fn cancel(&self) {
        let prior = std::mem::replace(&mut *self.state.lock().unwrap(), ReadState::Closed);
        if let ReadState::Sent(id) = prior {
            self.client.router.lock().unwrap().pending.remove(&id);
        }
        self.changed.notify_all();
    }

    pub fn resolve(&self, thread: &str, turn: &str) -> io::Result<TurnRead> {
        {
            let mut state = self.state.lock().unwrap();
            if *state != ReadState::Ready || thread.trim().is_empty() || turn.trim().is_empty() {
                return Ok(TurnRead::Missing);
            }
            *state = ReadState::Waiting;
        }
        let result = self.read(thread, turn);
        self.cancel();
        result
    }

    fn read(&self, thread: &str, turn: &str) -> io::Result<TurnRead> {
        let request = json!({"threadId":thread,"includeTurns":true}).to_string();
        for attempt in 0.. {
            if Instant::now() >= self.deadline || *self.state.lock().unwrap() == ReadState::Closed {
                break;
            }
            // Do not hold the cancellation mutex while writing to a child.
            let (id, inbox) = self.client.send_request("thread/read", &request)?;
            {
                let mut state = self.state.lock().unwrap();
                if *state == ReadState::Closed {
                    self.client.router.lock().unwrap().pending.remove(&id);
                    break;
                }
                *state = ReadState::Sent(id);
            }
            let Ok(Some(data)) =
                inbox.recv_timeout(self.deadline.saturating_duration_since(Instant::now()))
            else {
                break;
            };
            let reply = original_turn(&data, thread, turn, attempt)?;
            let mut state = self.state.lock().unwrap();
            if *state == ReadState::Closed || Instant::now() >= self.deadline {
                break;
            }
            let TurnRead::Retry(delay) = reply else {
                return Ok(reply);
            };
            if delay >= self.deadline.saturating_duration_since(Instant::now()) {
                break;
            }
            *state = ReadState::Waiting;
            let (state, _) = self
                .changed
                .wait_timeout_while(state, delay, |s| *s == ReadState::Waiting)
                .unwrap();
            if *state == ReadState::Closed {
                break;
            }
        }
        Ok(TurnRead::Missing)
    }
}

#[test]
fn cancelled_snapshot_drops_only_its_own_reply() {
    let client = Arc::new(Client::default());
    let read = client.terminal_read(Duration::from_secs(1));
    let (id, expired) = client
        .router
        .lock()
        .unwrap()
        .reserve("thread/read".into())
        .unwrap();
    let (live, pending) = client
        .router
        .lock()
        .unwrap()
        .reserve("turn/interrupt".into())
        .unwrap();
    *read.state.lock().unwrap() = ReadState::Sent(id);
    read.cancel();
    assert!(expired.try_recv().is_err());
    for id in [id, live] {
        client
            .router
            .lock()
            .unwrap()
            .route(json!({"id":id,"result":{}}).to_string().into_bytes())
            .unwrap();
    }
    assert!(pending.try_recv().unwrap().is_some());
    assert_eq!(read.resolve("t", "a").unwrap(), TurnRead::Missing);
    assert_eq!(
        client
            .terminal_read(Duration::ZERO)
            .resolve("t", "a")
            .unwrap(),
        TurnRead::Missing
    );
    assert_eq!(client.router.lock().unwrap().serial, live);
}

#[cfg(feature = "python")]
pub(crate) use python::RuntimeRouter;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::{
        exceptions::{PyConnectionError, PyTimeoutError, PyValueError},
        prelude::*,
        types::PyBytes,
    };
    use std::{ffi::OsString, path::PathBuf};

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

    #[pymethods]
    impl TerminalRead {
        fn receive<'py>(
            &self,
            py: Python<'py>,
            thread: &str,
            turn: &str,
            error: &Bound<'py, PyAny>,
        ) -> PyResult<Option<Bound<'py, PyAny>>> {
            use pyo3::types::IntoPyDict;
            match py.detach(|| self.resolve(thread, turn))? {
                TurnRead::Foreign => Err(PyErr::from_value(error.call(
                    ("xiaox_scope_mismatch", "Readback belongs to another thread"),
                    Some(&[("outcome_unknown", true)].into_py_dict(py)?),
                )?)),
                TurnRead::Terminal(raw) => {
                    Ok(Some(py.import("json")?.call_method1("loads", (raw,))?))
                }
                TurnRead::Missing | TurnRead::Retry(_) => Ok(None),
            }
        }
        fn close(&self) {
            self.cancel();
        }
    }

    #[pyclass(module = "xcagi_core")]
    struct Mailbox(Mutex<Inbox<Vec<u8>>>);

    #[pymethods]
    impl Mailbox {
        fn receive<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
            let data = py
                .detach(|| self.0.lock().unwrap().recv())
                .map_err(|_| RouteError::Closed)?
                .ok_or_else(|| {
                    PyValueError::new_err("Runtime rejected request or returned invalid data")
                })?;
            Ok(PyBytes::new(py, &data))
        }
    }

    #[pyclass(module = "xcagi_core")]
    struct Process {
        #[pyo3(get)]
        pid: u32,
        #[pyo3(get)]
        returncode: Option<i32>,
        child: Child,
        #[cfg(unix)]
        private: bool,
    }
    #[pymethods]
    impl Process {
        #[cfg(unix)]
        fn stop_group(&self) -> bool {
            self.private
                && self.returncode.is_none()
                && crate::workspace::process::stop_session(&self.child)
        }
        fn poll(&mut self) -> io::Result<Option<i32>> {
            #[cfg(unix)]
            if self.private && self.returncode.is_none() {
                // A normal exit can leave pipe writers behind. Keep the pid reserved until cleanup.
                if !crate::workspace::process::exited(&self.child)? {
                    return Ok(None);
                }
                self.stop_group();
            }
            self.returncode = self.child.try_wait()?.map(|s| s.code().unwrap_or(-1));
            Ok(self.returncode)
        }
        fn finish(&mut self, py: Python<'_>) -> PyResult<()> {
            py.detach(|| {
                #[cfg(unix)]
                self.stop_group();
                if self.poll()?.is_none() {
                    self.child.kill()?;
                    let start = Instant::now();
                    while self.poll()?.is_none() {
                        if start.elapsed() >= Duration::from_secs(3) {
                            return Err(PyTimeoutError::new_err("Runtime did not exit"));
                        }
                        thread::sleep(Duration::from_millis(5));
                    }
                }
                Ok(())
            })
        }
    }

    #[pyclass(module = "xcagi_core")]
    pub(crate) struct RuntimeRouter(Arc<Client>);

    #[pymethods]
    impl RuntimeRouter {
        #[new]
        fn new() -> Self {
            Self(Arc::default())
        }
        #[staticmethod]
        #[pyo3(signature = (argv, cwd, env=None))]
        fn start(
            py: Python<'_>,
            argv: Vec<OsString>,
            cwd: PathBuf,
            env: Option<HashMap<String, String>>,
        ) -> PyResult<(Self, Process)> {
            let (binary, args) = argv
                .split_first()
                .ok_or_else(|| PyValueError::new_err("Empty command"))?;
            #[cfg(unix)]
            let private = env.is_some();
            let (client, child) = py.detach(|| match env {
                #[cfg(unix)]
                Some(env) if args.is_empty() => Client::launch(binary.as_ref(), &cwd, env),
                Some(_) => Err(io::ErrorKind::InvalidInput.into()),
                None => Client::spawn(Command::new(binary).args(args).current_dir(cwd)),
            })?;
            Ok((
                Self(client),
                Process {
                    pid: child.id(),
                    #[cfg(unix)]
                    private,
                    child,
                    returncode: None,
                },
            ))
        }
        fn request(&self, py: Python<'_>, method: &str, params: &str) -> PyResult<Mailbox> {
            let inbox = py.detach(|| self.0.request(method, params)).map_err(|e| {
                if e.kind() == io::ErrorKind::NotConnected {
                    PyErr::from(RouteError::Closed)
                } else {
                    e.into()
                }
            })?;
            Ok(Mailbox(Mutex::new(inbox)))
        }
        fn terminal_read(&self, timeout: f64) -> PyResult<TerminalRead> {
            Ok(self.0.terminal_read(
                Duration::try_from_secs_f64(timeout)
                    .map_err(|_| PyValueError::new_err("Invalid timeout"))?,
            ))
        }
        fn handshake(&self, py: Python<'_>, workspace: bool) -> io::Result<bool> {
            py.detach(|| self.0.handshake(workspace))
        }
        fn open_thread(
            &self,
            py: Python<'_>,
            policy: (&str, &str, bool),
            binding: (&str, PathBuf),
            instructions: Option<&str>,
            resume: Option<&str>,
            error: &Bound<'_, PyAny>,
        ) -> PyResult<String> {
            let (cwd, model, workspace) = policy;
            let (scope, path) = binding;
            match py.detach(|| {
                self.0.open_thread(
                    &wire::ThreadPolicy {
                        cwd,
                        model,
                        workspace,
                    },
                    (scope, &path),
                    instructions,
                    resume,
                )
            })? {
                Ok(id) => Ok(id),
                Err(detail) => Err(PyErr::from_value(error.call1(detail)?)),
            }
        }
        fn initialized(&self, py: Python<'_>) -> io::Result<()> {
            py.detach(|| self.0.initialized())
        }
        fn reserve(&self, method: String) -> PyResult<(u64, Mailbox)> {
            let (id, inbox) = self.0.router.lock().unwrap().reserve(method)?;
            Ok((id, Mailbox(Mutex::new(inbox))))
        }
        fn subscribe(&self) -> PyResult<Mailbox> {
            Ok(Mailbox(Mutex::new(self.0.subscribe()?)))
        }
        fn unsubscribe(&self) {
            self.0.unsubscribe()
        }
        fn close(&self) -> bool {
            self.0.close()
        }
        fn route(&self, line: &[u8]) -> PyResult<Option<String>> {
            Ok(self.0.router.lock().unwrap().route(line.to_vec())?)
        }
    }
}

#[test]
fn shutdown_and_malformed_frames_wake_waiters() {
    let client = Client::default();
    let events = client.subscribe().unwrap();
    for bad in ["{}\n{}", "{"] {
        assert!(client.request("turn/start", bad).is_err());
    }
    assert_eq!(
        client.pump(&b"bad"[..]).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
    client.close();
    assert!(events.try_recv().is_err());
    assert!(client.pump(&b"bad"[..]).is_ok());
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
