//! Codex 0.171.0 session/turn.rs sampling loop. The host supplies authenticated
//! I/O and persists each notification before asking for the next operation.
use crate::{
    lifecycle::valid_identity,
    model_tools::{ModelCall, ToolKind},
    provider::Responses,
    wire::History,
};
use serde_json::{json, Value};
use std::collections::VecDeque;

type Result<T> = std::result::Result<T, String>;
const ORDER: &str = "xiaox_session_invalid";
const TOOL: &str = "xiaox_tool_contract_invalid";

enum Phase {
    Idle,
    Sample,
    Stream(Box<Responses>),
    Compacting(Box<Responses>),
    Dispatch,
    Started(Vec<ModelCall>),
    Await(Vec<Invocation>),
    Failed,
}

// Codex tools/parallel.rs uses read vs exclusive admission. Grant only a
// contiguous window of independent host-approved reads. The SQL claim remains
// authoritative when each individual request reaches the bridge.
struct Invocation {
    call: ModelCall,
    completion: Option<(Value, Value)>,
}

fn business(call: &ModelCall) -> bool {
    call.kind == ToolKind::Mcp && matches!(call.name.as_str(), "execute_action" | "execute_read")
}

fn independent_read(
    call: &ModelCall,
    group: &[ModelCall],
    eligible: &mut impl FnMut(&str, &str, &str, &str) -> bool,
) -> bool {
    if !business(call) {
        return false;
    }
    let args = &call.parsed;
    let fields = &crate::mcp::BRIDGE[&call.name]["inputSchema"]["properties"];
    let (Some(row), Some(tool), Some(action)) = (
        args.as_object(),
        args["tool_id"].as_str(),
        args["action"].as_str(),
    ) else {
        return false;
    };
    let exact = |value: &str| valid_identity(value) && value.trim() == value;
    if !exact(tool)
        || !exact(action)
        || !args["params"].is_object()
        // Expansion can alias an explicit request for the same records.
        || args["params"].get("original_batch").is_some()
        || row
            .keys()
            .any(|k| k == "goal_node_id" || fields.get(k).is_none())
        || row.get("call_id").is_some_and(|v| {
            !v.as_str()
                .is_some_and(|s| exact(s) && s.chars().count() <= 160)
        })
    {
        return false;
    }
    let digest = match args.get("schema_digest") {
        None => "",
        Some(Value::String(s))
            if s.len() == 64
                && s.bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()) =>
        {
            s.as_str()
        }
        _ => return false,
    };
    !group.iter().any(|previous| {
        let before = &previous.parsed;
        (row.contains_key("call_id") && args["call_id"] == before["call_id"])
            || ["tool_id", "action", "params"]
                .iter()
                .all(|key| args[key] == before[key])
    }) && eligible(&call.name, tool, action, digest)
}

#[cfg_attr(feature = "python", pyo3::pyclass(module = "xcagi_core"))]
pub struct Sampling {
    history: History,
    thread: String,
    instructions: String,
    tools: Value,
    turn: String,
    schema: Option<Value>,
    max_bytes: usize,
    remaining: usize,
    index: usize,
    phase: Phase,
    calls: VecDeque<ModelCall>,
    output: Vec<Value>,
    replies: Vec<Value>,
    notices: VecDeque<Value>,
}

impl Sampling {
    pub fn open(
        scope: &str,
        thread: &str,
        model: &str,
        instructions: &str,
        tools: Value,
        snapshot: Option<Value>,
        injected: &[Value],
    ) -> Result<Self> {
        Self::open_bound(
            scope,
            thread,
            model,
            instructions,
            (tools, false),
            snapshot,
            injected,
        )
    }
    pub fn open_bound(
        scope: &str,
        thread: &str,
        model: &str,
        instructions: &str,
        (tools, workspace): (Value, bool),
        snapshot: Option<Value>,
        injected: &[Value],
    ) -> Result<Self> {
        let history = match snapshot {
            Some(saved) if injected.is_empty() => {
                History::restore(scope, thread, model, workspace, saved)?
            }
            Some(_) => return Err(ORDER.into()),
            None => {
                let mut h = History::new(scope, thread, model, workspace)?;
                h.inject(injected)?;
                h
            }
        };
        Ok(Self {
            history,
            thread: thread.into(),
            instructions: instructions.into(),
            tools,
            turn: String::new(),
            schema: None,
            max_bytes: 0,
            remaining: 0,
            index: 0,
            phase: Phase::Idle,
            calls: VecDeque::new(),
            output: vec![],
            replies: vec![],
            notices: VecDeque::new(),
        })
    }
    pub fn checkpoint(&self) -> Result<Value> {
        if !matches!(self.phase, Phase::Idle) {
            return Err(ORDER.into());
        }
        Ok(self.history.snapshot())
    }
    pub fn begin(
        &mut self,
        turn: &str,
        text: Option<&str>,
        feedback: Option<&str>,
        schema: Option<Value>,
        max_bytes: usize,
        budget: usize,
    ) -> Result<()> {
        if !matches!(self.phase, Phase::Idle) || !valid_identity(turn) || turn == self.turn {
            return Err(ORDER.into());
        }
        self.history.begin(text, feedback)?;
        self.schema = schema;
        self.turn = turn.into();
        self.max_bytes = max_bytes;
        self.remaining = budget;
        self.index = 0;
        self.phase = Phase::Sample;
        Ok(())
    }
    pub fn summarize(&mut self, turn: &str, max_bytes: usize) -> Result<Value> {
        if !matches!(self.phase, Phase::Idle) || !valid_identity(turn) || self.turn == turn {
            return Err(ORDER.into());
        }
        let body = self.history.summary_request(max_bytes)?;
        self.turn = turn.into();
        self.phase = Phase::Compacting(Box::new(Responses::new(&self.thread, turn, 1)));
        Ok(body)
    }

    pub fn finish_summary(&mut self) -> Result<Value> {
        let Phase::Compacting(stream) = self.take() else {
            return Err(ORDER.into());
        };
        let (response, _) =
            stream.finish(&crate::model_tools::ModelToolContract::new(vec![], false))?;
        self.history.commit_summary(&response)?;
        self.phase = Phase::Idle;
        self.checkpoint()
    }

    pub fn line(&mut self, line: &str) -> Result<Vec<Value>> {
        let (Phase::Stream(stream) | Phase::Compacting(stream)) = &mut self.phase else {
            return Err(ORDER.into());
        };
        let result = stream.line(line);
        if result.is_err() {
            self.phase = Phase::Failed
        }
        result
    }
    pub fn finish(&mut self) -> Result<()> {
        let Phase::Stream(stream) = self.take() else {
            return Err(ORDER.into());
        };
        let contract = self.history.contract()?;
        let (mut response, notices) = stream.finish(contract)?;
        self.calls = contract
            .settled_calls(&self.thread, &self.turn, &response)
            .map_err(|_| TOOL)?
            .into();
        let Value::Array(output) = response["output"].take() else {
            return Err(TOOL.into());
        };
        self.history.preflight(&output)?;
        // Validate the entire batch before even its first MCP side effect.
        for call in &self.calls {
            if call.kind == ToolKind::Workspace {
                crate::workspace::validate(&call.name, &call.parsed)?;
            }
        }
        self.output = output;
        self.notices = notices.into();
        self.phase = Phase::Dispatch;
        Ok(())
    }
    pub fn has_read_candidates(&self) -> bool {
        self.calls
            .iter()
            .zip(self.calls.iter().skip(1))
            .any(|(a, b)| business(a) && business(b))
    }
    fn take(&mut self) -> Phase {
        std::mem::replace(&mut self.phase, Phase::Failed)
    }

    // A workspace call never crosses the MCP receipt interface. Consume its
    // validated invocation once, even if execution fails before an exit code.
    pub fn execute_workspace(
        &mut self,
        scope: &str,
        run: impl FnOnce(&str, &Value) -> std::io::Result<Value>,
    ) -> std::io::Result<()> {
        use std::io::{Error, ErrorKind};
        let invalid = || Error::new(ErrorKind::InvalidData, ORDER);
        if !self.history.owns_workspace(scope) {
            return Err(ErrorKind::PermissionDenied.into());
        }
        let Phase::Await(mut group) = self.take() else {
            return Err(invalid());
        };
        let Some(slot) = group
            .pop()
            .filter(|s| group.is_empty() && s.call.kind == ToolKind::Workspace)
        else {
            return Err(invalid());
        };
        let started = std::time::Instant::now();
        let result = run(&slot.call.name, &slot.call.parsed)?;
        let (params, reply) = slot
            .call
            .completed(&result, started.elapsed().as_millis() as u64)
            .map_err(|_| invalid())?;
        self.publish(params, reply);
        self.phase = Phase::Dispatch;
        Ok(())
    }

    fn publish(&mut self, params: Value, reply: Value) {
        self.replies.push(reply);
        self.notices
            .push_back(json!({"method":"item/completed","params":params}));
    }

    pub fn receipt(&mut self, call_id: &str, result: &Value, duration_ms: u64) -> Result<()> {
        let Phase::Await(mut group) = self.take() else {
            return Err(ORDER.into());
        };
        let slot = group
            .iter_mut()
            .find(|s| {
                s.call.kind == ToolKind::Mcp && s.call.call_id == call_id && s.completion.is_none()
            })
            .ok_or(TOOL)?;
        slot.completion = Some(slot.call.completed(result, duration_ms).map_err(|_| TOOL)?);
        if group.iter().any(|s| s.completion.is_none()) {
            self.phase = Phase::Await(group);
            return Ok(());
        }
        // As in session/turn.rs FuturesOrdered, preserve original request
        // order even if a later read returned first.
        for slot in group {
            let (params, reply) = slot.completion.ok_or(ORDER)?;
            self.publish(params, reply);
        }
        self.phase = Phase::Dispatch;
        Ok(())
    }
    pub fn advance(&mut self) -> Result<(&'static str, Value)> {
        self.advance_with(1, |_, _, _, _| false)
    }
    pub fn advance_with(
        &mut self,
        limit: usize,
        eligible: impl FnMut(&str, &str, &str, &str) -> bool,
    ) -> Result<(&'static str, Value)> {
        self.advance_with_budget(limit, eligible, |_| Ok(true))
    }
    pub fn advance_with_budget(
        &mut self,
        limit: usize,
        eligible: impl FnMut(&str, &str, &str, &str) -> bool,
        mut fits_context: impl FnMut(&Value) -> Result<bool>,
    ) -> Result<(&'static str, Value)> {
        self.advance_checked(limit, eligible, None, |body, _| fits_context(body))
    }

    fn advance_checked(
        &mut self,
        limit: usize,
        mut eligible: impl FnMut(&str, &str, &str, &str) -> bool,
        mut encoded: Option<&mut Vec<u8>>,
        mut fits_context: impl FnMut(&Value, &[u8]) -> Result<bool>,
    ) -> Result<(&'static str, Value)> {
        loop {
            if matches!(self.phase, Phase::Dispatch | Phase::Started(_)) {
                if let Some(event) = self.notices.pop_front() {
                    return Ok(("notify", event));
                }
            }
            match self.take() {
                Phase::Sample => {
                    self.remaining = self.remaining.checked_sub(1).ok_or("model_call_limit")?;
                    let body = loop {
                        match self.history.request_into(
                            &self.instructions,
                            &self.tools,
                            self.schema.as_ref(),
                            self.max_bytes,
                            encoded.as_deref_mut(),
                        ) {
                            Ok(body) => {
                                if fits_context(
                                    &body,
                                    encoded.as_deref().map_or(&[][..], Vec::as_slice),
                                )? {
                                    break body;
                                }
                                self.history.compact()?;
                            }
                            Err("xiaox_context_limit") => self.history.compact()?,
                            Err(code) => return Err(code.into()),
                        }
                    };
                    self.index += 1;
                    self.phase = Phase::Stream(Box::new(Responses::new(
                        &self.thread,
                        &self.turn,
                        self.index,
                    )));
                    return Ok(("sample", body));
                }
                Phase::Dispatch => {
                    if let Some(call) = self.calls.pop_front() {
                        match call.kind {
                            ToolKind::Mcp | ToolKind::Workspace => {
                                let mut group = vec![call];
                                if limit > 1
                                    && !self.calls.is_empty()
                                    && independent_read(&group[0], &[], &mut eligible)
                                {
                                    while group.len() < limit
                                        && self.calls.front().is_some_and(|next| {
                                            independent_read(next, &group, &mut eligible)
                                        })
                                    {
                                        group.push(self.calls.pop_front().ok_or(ORDER)?);
                                    }
                                }
                                for item in &group {
                                    let params = item.started().map_err(|_| TOOL)?;
                                    self.notices.push_back(
                                        json!({"method":"item/started","params":params}),
                                    );
                                }
                                self.phase = Phase::Started(group);
                                continue;
                            }
                            ToolKind::Plan => {
                                let (params, reply) = call.plan_update().map_err(|_| TOOL)?;
                                self.replies.push(reply);
                                self.phase = Phase::Dispatch;
                                if let Some(params) = params {
                                    return Ok((
                                        "notify",
                                        json!({"method":"turn/plan/updated","params":params}),
                                    ));
                                }
                                continue;
                            }
                        }
                    }
                    let follow_up = !self.replies.is_empty();
                    self.history.append(
                        std::mem::take(&mut self.output),
                        std::mem::take(&mut self.replies),
                    )?;
                    if !follow_up {
                        self.phase = Phase::Idle;
                        return Ok(("checkpoint", self.checkpoint()?));
                    }
                    self.phase = Phase::Sample;
                }
                Phase::Started(group) => {
                    let workspace =
                        matches!(group.as_slice(), [call] if call.kind == ToolKind::Workspace);
                    let mut commands = Vec::with_capacity(group.len());
                    let mut pending = Vec::with_capacity(group.len());
                    for call in group {
                        if !workspace {
                            commands.push(json!({"name":call.name,"arguments":call.parsed,"meta":call.metadata()}));
                        }
                        pending.push(Invocation {
                            call,
                            completion: None,
                        });
                    }
                    self.phase = Phase::Await(pending);
                    return if workspace {
                        Ok(("workspace", Value::Null))
                    } else if commands.len() == 1 {
                        Ok(("mcp", commands.pop().ok_or(ORDER)?))
                    } else {
                        Ok(("mcp_batch", Value::Array(commands)))
                    };
                }
                _ => return Err(ORDER.into()),
            }
        }
    }
}

#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::{exceptions::PyValueError, prelude::*, types::PyString};
    fn parse(value: &str) -> PyResult<Value> {
        serde_json::from_str(value).map_err(|_| PyValueError::new_err(ORDER))
    }
    impl Sampling {
        fn poll_payload<'py>(
            &mut self,
            py: Python<'py>,
            structured: bool,
            limit: usize,
            eligible: Option<&Bound<'_, PyAny>>,
            fits_context: Option<&Bound<'_, PyAny>>,
        ) -> PyResult<(&'static str, Bound<'py, PyAny>)> {
            let mut request = None;
            let mut failure = None;
            let mut capacity_failure = None;
            let mut encoded = Vec::new();
            let next = self.advance_checked(
                limit,
                |name, tool, action, digest| {
                    let Some(callback) = eligible else {
                        return false;
                    };
                    match callback
                        .call1((name, tool, action, digest))
                        .and_then(|v| v.extract::<bool>())
                    {
                        Ok(allowed) => allowed,
                        Err(err) => {
                            failure = Some(err);
                            false
                        }
                    }
                },
                Some(&mut encoded),
                |_, bytes| {
                    // Decode once. The exact immutable text checked for capacity
                    // becomes the request, and rejected projections never escape.
                    let fits = PyString::from_bytes(py, bytes).and_then(|body| {
                        let accepted = match fits_context {
                            Some(callback) => callback.call1((&body,))?.extract::<bool>()?,
                            None => true,
                        };
                        request = accepted.then_some(body);
                        Ok(accepted)
                    });
                    match fits {
                        Ok(fits) => Ok(fits),
                        Err(err) => {
                            capacity_failure = Some(err);
                            Err(ORDER.into())
                        }
                    }
                },
            );
            if let Some(err) = failure.or(capacity_failure) {
                self.phase = Phase::Failed;
                return Err(err);
            }
            let (kind, value) = next.map_err(PyValueError::new_err)?;
            let data = match kind {
                "sample" => request
                    .ok_or_else(|| PyValueError::new_err(ORDER))?
                    .into_any(),
                _ if structured && kind != "checkpoint" => pythonize::pythonize(py, &value)?,
                _ => value.to_string().into_pyobject(py)?.into_any(),
            };
            Ok((kind, data))
        }
    }
    #[pymethods]
    impl Sampling {
        #[new]
        fn create(
            scope: &str,
            thread: &str,
            model: &str,
            instructions: &str,
            options: &str,
            snapshot: Option<&str>,
        ) -> PyResult<Self> {
            let mut args = parse(options)?;
            let saved = snapshot.map(parse).transpose()?;
            let workspace = match args.get("workspace") {
                None => false,
                Some(Value::Bool(enabled)) => *enabled,
                _ => return Err(PyValueError::new_err(ORDER)),
            };
            Self::open_bound(
                scope,
                thread,
                model,
                instructions,
                (args["tools"].take(), workspace),
                saved,
                args["items"]
                    .as_array()
                    .ok_or_else(|| PyValueError::new_err(ORDER))?,
            )
            .map_err(PyValueError::new_err)
        }
        fn snapshot(&self) -> PyResult<String> {
            Ok(self
                .checkpoint()
                .map_err(PyValueError::new_err)?
                .to_string())
        }
        fn compact_request(&mut self, turn: &str, max_bytes: usize) -> PyResult<String> {
            Ok(self
                .summarize(turn, max_bytes)
                .map_err(PyValueError::new_err)?
                .to_string())
        }
        fn compact_result(&mut self) -> PyResult<String> {
            Ok(self
                .finish_summary()
                .map_err(PyValueError::new_err)?
                .to_string())
        }
        fn start(
            &mut self,
            turn: &str,
            max_bytes: usize,
            budget: usize,
            text: Option<&str>,
            feedback: Option<&str>,
            schema: Option<&str>,
        ) -> PyResult<()> {
            self.begin(
                turn,
                text,
                feedback,
                schema.map(parse).transpose()?,
                max_bytes,
                budget,
            )
            .map_err(PyValueError::new_err)
        }
        #[pyo3(signature = (limit=1, eligible=None, fits_context=None))]
        fn poll<'py>(
            &mut self,
            py: Python<'py>,
            limit: usize,
            eligible: Option<&Bound<'_, PyAny>>,
            fits_context: Option<&Bound<'_, PyAny>>,
        ) -> PyResult<(&'static str, Bound<'py, PyAny>)> {
            self.poll_payload(py, false, limit, eligible, fits_context)
        }
        // Only requests and durable checkpoints need an encoded carrier. Keep
        // notifications and MCP arguments structured until the host consumes them.
        #[pyo3(signature = (limit=1, eligible=None, fits_context=None))]
        fn poll_host<'py>(
            &mut self,
            py: Python<'py>,
            limit: usize,
            eligible: Option<&Bound<'_, PyAny>>,
            fits_context: Option<&Bound<'_, PyAny>>,
        ) -> PyResult<(&'static str, Bound<'py, PyAny>)> {
            self.poll_payload(py, true, limit, eligible, fits_context)
        }
        fn push_host<'py>(&mut self, py: Python<'py>, line: &str) -> PyResult<Bound<'py, PyAny>> {
            let notices = self.line(line).map_err(PyValueError::new_err)?;
            Ok(pythonize::pythonize(py, &notices)?)
        }
        fn push(&mut self, line: &str) -> PyResult<Vec<String>> {
            Ok(self
                .line(line)
                .map_err(PyValueError::new_err)?
                .iter()
                .map(Value::to_string)
                .collect())
        }
        fn eof(&mut self) -> PyResult<bool> {
            self.finish().map_err(PyValueError::new_err)?;
            Ok(self.has_read_candidates())
        }
        fn settle(&mut self, call_id: &str, result: &str, duration_ms: u64) -> PyResult<()> {
            self.receipt(call_id, &parse(result)?, duration_ms)
                .map_err(PyValueError::new_err)
        }
    }
}

#[test]
fn workspace_is_bound_exclusive_and_receipted_once() {
    let tools = json!([{"name":"task_evidence","inputSchema":{"type":"object"}}]);
    let start = |workspace| {
        let mut s =
            Sampling::open_bound("s", "t", "m", "", (tools.clone(), workspace), None, &[]).unwrap();
        s.begin("turn", Some("task"), None, None, 65536, 2).unwrap();
        let (_, request) = s.advance().unwrap();
        for name in ["exec_command", "write_stdin"] {
            assert_eq!(
                request["tools"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|t| t["name"] == name),
                workspace
            );
        }
        s
    };
    let finish = |s: &mut Sampling, output: Value| {
        let event = json!({"type":"response.completed","response":{"status":"completed","model":"m",
            "output":output,"usage":{"input_tokens":9,"output_tokens":3}}});
        s.line(&format!("data: {event}"))?;
        s.line("")?;
        s.finish()
    };
    let call = json!({"type":"function_call","name":"exec_command","call_id":"a","arguments":r#"{"cmd":"pwd"}"#});
    let follow = json!({"type":"function_call","name":"write_stdin","call_id":"b","arguments":r#"{"session_id":1,"chars":""}"#});
    assert!(finish(&mut start(false), json!([call])).is_err());
    for invalid in [
        json!({"type":"function_call_output","call_id":"a","output":"fake"}),
        json!({"type":"function_call","name":"write_stdin","call_id":"b","arguments":"{}"}),
    ] {
        let mut s = start(true);
        assert!(finish(&mut s, json!([call, invalid])).is_err());
        assert!(s.advance().is_err());
    }
    let mut s = start(true);
    finish(&mut s, json!([call, follow])).unwrap();
    assert_eq!(
        s.advance().unwrap().1["method"],
        "thread/tokenUsage/updated"
    );
    for id in ["a", "b"] {
        let (_, start) = s.advance_with(4, |_, _, _, _| panic!()).unwrap();
        assert_eq!(start["method"], "item/started");
        assert_eq!(start["params"]["item"]["type"], "commandExecution");
        let (kind, command) = s.advance().unwrap();
        assert_eq!(kind, "workspace");
        assert!(command.is_null());
        assert!(s.execute_workspace("foreign", |_, _| panic!()).is_err());
        s.execute_workspace("s", |name, args| {
            if id == "a" {
                assert_eq!((name, &args["cmd"]), ("exec_command", &json!("pwd")));
            } else {
                assert_eq!((name, &args["session_id"]), ("write_stdin", &json!(1)));
            }
            Ok(json!({"status":"completed","cwd":".","processId":null,"exitCode":0,"output":"verified"}))
        }).unwrap();
        let (_, end) = s.advance().unwrap();
        assert_eq!(end["method"], "item/completed");
        assert_eq!(end["params"]["item"]["id"], id);
    }
    let (_, next) = s.advance().unwrap();
    assert_eq!(
        next["input"][3],
        json!({"type":"function_call_output","call_id":"a","output":"verified"})
    );
    let saved = s.history.snapshot();
    assert!(History::restore("s", "t", "m", false, saved.clone()).is_err());
    assert!(History::restore("s", "t", "m", true, saved).is_ok());
    assert!(finish(&mut s, json!([call])).is_err());
}

#[cfg(test)]
mod tests;
