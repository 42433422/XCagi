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
    Dispatch,
    Started(ModelCall),
    Await(ModelCall),
    Failed,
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
        let history = match snapshot {
            Some(saved) if injected.is_empty() => {
                History::restore(scope, thread, model, false, saved)?
            }
            Some(_) => return Err(ORDER.into()),
            None => {
                let mut h = History::new(scope, thread, model, false)?;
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
    pub fn line(&mut self, line: &str) -> Result<Vec<Value>> {
        let Phase::Stream(stream) = &mut self.phase else {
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
        self.output = output;
        self.notices = notices.into();
        self.phase = Phase::Dispatch;
        Ok(())
    }
    fn take(&mut self) -> Phase {
        std::mem::replace(&mut self.phase, Phase::Failed)
    }

    pub fn receipt(&mut self, call_id: &str, result: &Value, duration_ms: u64) -> Result<()> {
        let Phase::Await(call) = self.take() else {
            return Err(ORDER.into());
        };
        if call.call_id != call_id {
            return Err(TOOL.into());
        }
        let (params, reply) = call.mcp_completed(result, duration_ms).map_err(|_| TOOL)?;
        self.replies.push(reply);
        self.notices
            .push_back(json!({"method":"item/completed","params":params}));
        self.phase = Phase::Dispatch;
        Ok(())
    }
    pub fn advance(&mut self) -> Result<(&'static str, Value)> {
        loop {
            match self.take() {
                Phase::Sample => {
                    self.remaining = self.remaining.checked_sub(1).ok_or("model_call_limit")?;
                    let body = loop {
                        match self.history.request(
                            &self.instructions,
                            &self.tools,
                            self.schema.as_ref(),
                            self.max_bytes,
                        ) {
                            Ok(body) => break body,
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
                    if let Some(event) = self.notices.pop_front() {
                        self.phase = Phase::Dispatch;
                        return Ok(("notify", event));
                    }
                    if let Some(call) = self.calls.pop_front() {
                        match call.kind {
                            ToolKind::Mcp => {
                                let params = call.mcp_started().map_err(|_| TOOL)?;
                                self.phase = Phase::Started(call);
                                return Ok((
                                    "notify",
                                    json!({"method":"item/started","params":params}),
                                ));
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
                            ToolKind::Workspace => return Err(TOOL.into()),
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
                Phase::Started(call) => {
                    let command =
                        json!({"name":call.name,"arguments":call.parsed,"meta":call.metadata()});
                    self.phase = Phase::Await(call);
                    return Ok(("mcp", command));
                }
                _ => return Err(ORDER.into()),
            }
        }
    }
}

#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::{exceptions::PyValueError, prelude::*};
    fn parse(value: &str) -> PyResult<Value> {
        serde_json::from_str(value).map_err(|_| PyValueError::new_err(ORDER))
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
        ) -> PyResult<Self> {
            let mut args = parse(options)?;
            let saved = args.get_mut("snapshot").map(Value::take);
            Self::open(
                scope,
                thread,
                model,
                instructions,
                args["tools"].take(),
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
        fn start(
            &mut self,
            turn: &str,
            max_bytes: usize,
            budget: usize,
            input: &str,
        ) -> PyResult<()> {
            let mut args = parse(input)?;
            let schema = args
                .get_mut("schema")
                .filter(|v| !v.is_null())
                .map(Value::take);
            self.begin(
                turn,
                args["text"].as_str(),
                args["feedback"].as_str(),
                schema,
                max_bytes,
                budget,
            )
            .map_err(PyValueError::new_err)
        }
        fn poll(&mut self) -> PyResult<(&'static str, String)> {
            let (kind, value) = self.advance().map_err(PyValueError::new_err)?;
            Ok((kind, value.to_string()))
        }
        fn push(&mut self, line: &str) -> PyResult<Vec<String>> {
            Ok(self
                .line(line)
                .map_err(PyValueError::new_err)?
                .iter()
                .map(Value::to_string)
                .collect())
        }
        fn eof(&mut self) -> PyResult<()> {
            self.finish().map_err(PyValueError::new_err)
        }
        fn settle(&mut self, call_id: &str, result: &str, duration_ms: u64) -> PyResult<()> {
            self.receipt(call_id, &parse(result)?, duration_ms)
                .map_err(PyValueError::new_err)
        }
    }
}

#[cfg(test)]
mod tests;
