//! Consume only the private gateway's authenticated Responses stream.
//! Codex codex-api/src/sse/responses.rs separates display deltas from
//! completed output. XCAGI also waits for EOF before releasing any calls.
use super::ModelStream;
use crate::{
    context::response_usage, lifecycle::valid_identity, model_tools::ModelToolContract, request,
};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

const BAD: &str = "model_terminal_state_invalid";
const CONFLICT: &str = "model_tool_stream_conflict";
const EOF: &str = "model_stream_interrupted";
const LIMIT: usize = 16_777_216;
type Result<T> = std::result::Result<T, String>;

pub struct Responses {
    scope: Value,
    sample: usize,
    data: String,
    event_name: String,
    bytes: usize,
    model: Option<String>,
    response_id: Option<String>,
    stream: ModelStream<Value, ()>,
    terminal: Option<Value>,
    error: Option<String>,
}

impl Responses {
    pub fn new(thread: &str, turn: &str, sample: usize) -> Self {
        Self {
            scope: json!({"threadId":thread,"turnId":turn}),
            sample,
            data: String::new(),
            event_name: String::new(),
            bytes: 0,
            model: None,
            response_id: None,
            stream: ModelStream::new(""),
            terminal: None,
            error: None,
        }
    }

    fn notice(&self, method: &str, mut params: Value) -> Value {
        params["threadId"] = self.scope["threadId"].clone();
        params["turnId"] = self.scope["turnId"].clone();
        json!({"method":method,"params":params})
    }

    fn id(&self, index: u64) -> String {
        format!("response-{}-{index}", self.sample)
    }

    // httpx.aiter_lines removes line endings. A blank line dispatches an SSE
    // event, never a partial JSON value or a retained Last-Event-ID.
    pub fn line(&mut self, line: &str) -> Result<Vec<Value>> {
        if let Some(error) = &self.error {
            return Err(error.clone());
        }
        let result = self.read(line);
        if let Err(code) = &result {
            self.error = Some(code.clone());
        }
        result
    }

    fn read(&mut self, line: &str) -> Result<Vec<Value>> {
        if !line.is_empty() {
            if line.len() + self.data.len() > LIMIT {
                return Err("model_event_too_large".into());
            }
            let (field, value) = line.split_once(':').unwrap_or((line, ""));
            let value = value.strip_prefix(' ').unwrap_or(value);
            match field {
                "data" => {
                    self.data.push_str(value);
                    self.data.push('\n');
                }
                "event" => value.clone_into(&mut self.event_name),
                _ => {}
            }
            return Ok(vec![]);
        }
        let name = std::mem::take(&mut self.event_name);
        if self.data.is_empty() {
            return Ok(vec![]);
        }
        let raw = std::mem::take(&mut self.data);
        if raw.trim() == "[DONE]" {
            return self
                .terminal
                .as_ref()
                .map(|_| vec![])
                .ok_or_else(|| EOF.into());
        }
        let mut event: Value = serde_json::from_str(&raw).map_err(|_| "model_event_invalid")?;
        if !name.is_empty() && name != "message" && event.is_object() {
            if event.get("type").is_none() {
                event["type"] = name.into();
            } else if event["type"] != name {
                return Err(BAD.into());
            }
        }
        self.accept(event, raw.len())
    }

    pub fn event(&mut self, event: Value) -> Result<Vec<Value>> {
        if let Some(error) = &self.error {
            return Err(error.clone());
        }
        let bytes = event.to_string().len();
        let result = self.accept(event, bytes);
        if let Err(code) = &result {
            self.error = Some(code.clone());
        }
        result
    }

    fn accept(&mut self, event: Value, size: usize) -> Result<Vec<Value>> {
        let kind = event["type"].as_str().ok_or("model_event_invalid")?;
        if kind == "error" {
            // Never surface the provider's free-form message as a receipt.
            return Err(event["error"]["code"]
                .as_str()
                .filter(|c| {
                    !c.is_empty()
                        && c.len() <= 96
                        && c.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                })
                .unwrap_or("model_stream_error")
                .into());
        }
        if kind.starts_with("response.refusal.") || event["part"]["type"] == "refusal" {
            return Err("model_response_refused".into());
        }
        if kind == "response.cancelled" {
            return Err("model_response_cancelled".into());
        }
        self.stream.begin(size, LIMIT).map_err(|e| match e {
            super::StreamError::EventTooLarge => "model_event_too_large",
            _ => BAD,
        })?;
        if let Some(response) = event.get("response") {
            for (field, saved) in [("id", &mut self.response_id), ("model", &mut self.model)] {
                if response[field].is_null() && field == "id" && saved.is_none() {
                    continue;
                }
                let id = response[field]
                    .as_str()
                    .filter(|v| {
                        if field == "id" {
                            super::valid_provider_response_id(v)
                        } else {
                            valid_identity(v)
                        }
                    })
                    .ok_or("model_identity_missing")?;
                if saved.get_or_insert_with(|| id.to_owned()) != id {
                    return Err("model_response_identity_conflict".into());
                }
            }
        }
        if !event["response_id"].is_null()
            && (self.response_id.is_none()
                || event["response_id"].as_str() != self.response_id.as_deref())
        {
            return Err("model_response_identity_conflict".into());
        }
        self.stream
            .identify(self.model.is_some())
            .map_err(|_| "model_identity_missing")?;
        let stage = self.stream.stage(kind, false, None).map_err(|_| CONFLICT)?;
        if stage.terminal {
            let response = &event["response"];
            self.stream
                .terminal(kind, response["status"].as_str().ok_or(BAD)?)
                .map_err(|_| BAD)?;
            if let Some((reason, _)) = request::completion(&response).unwrap() {
                let status = if response["status"] == "completed" {
                    reason
                } else {
                    response["status"].as_str().ok_or(BAD)?
                };
                return Err(format!("model_response_{status}"));
            }
            self.terminal = Some(event);
            return Ok(vec![]);
        }
        let mut notices = vec![];
        if let Some(channel) = crate::delta_channel(kind) {
            let i = index(&event, "output_index")?;
            let delta = event["delta"].as_str().ok_or(BAD)?;
            let mut params = json!({"itemId":self.id(i),"delta":delta});
            let method = if channel == "reply" {
                "item/agentMessage/delta"
            } else {
                params["itemId"] = format!("reasoning-{}-{i}", self.sample).into();
                params["summaryIndex"] = index(&event, "summary_index")?.into();
                "item/reasoning/summaryTextDelta"
            };
            notices.push(self.notice(method, params));
        }
        if kind.starts_with("response.output_item.")
            || kind.starts_with("response.function_call_arguments.")
            || matches!(
                kind,
                "response.output_text.delta"
                    | "response.output_text.done"
                    | "response.content_part.done"
            )
        {
            self.bytes = self.bytes.saturating_add(size);
            if self.bytes > LIMIT || self.stream.frames.len() >= 65536 {
                return Err("model_tool_stream_too_large".into());
            }
            self.stream.frames.push(event);
        }
        Ok(notices)
    }

    /// Consume the stream exactly once. No tool proposal can leave through a
    /// delta, a .done item, an incomplete response or an earlier terminal.
    pub fn finish(mut self, tools: &ModelToolContract) -> Result<(Value, Vec<Value>)> {
        if let Some(error) = self.error {
            return Err(error);
        }
        if !self.data.is_empty() {
            return Err(EOF.into());
        }
        let mut envelope = self.terminal.take().ok_or(EOF)?;
        let response = envelope["response"].take();
        let measured = if response["usage"].is_null() {
            &envelope
        } else {
            &response
        };
        let usage = response_usage(measured)
            .unwrap()
            .ok_or("model_usage_invalid")?;
        let details = &measured["usage"];
        let breakdown = json!({"inputTokens":usage.prompt_tokens,"outputTokens":usage.completion_tokens,
            "totalTokens":usage.total_tokens,
            "cachedInputTokens":details["input_tokens_details"]["cached_tokens"].as_u64().unwrap_or(0),
            "cacheWriteInputTokens":details["input_tokens_details"]["cache_write_tokens"].as_u64().unwrap_or(0),
            "reasoningOutputTokens":details["output_tokens_details"]["reasoning_tokens"].as_u64().unwrap_or(0)});
        self.reconcile(tools, &response)?;
        let mut notices = Vec::new();
        let mut ids = HashSet::new();
        for (i, item) in response["output"].as_array().ok_or(BAD)?.iter().enumerate() {
            if !item["status"].is_null() && item["status"] != "completed" {
                return Err(BAD.into());
            }
            if !item["id"].is_null() {
                let id = item["id"]
                    .as_str()
                    .filter(|v| valid_identity(v))
                    .ok_or(BAD)?;
                if !ids.insert(id) {
                    return Err(CONFLICT.into());
                }
            }
            if item["type"] != "message" {
                continue;
            }
            let mut text = String::new();
            if item["role"] != "assistant" {
                return Err(BAD.into());
            }
            for part in item["content"].as_array().ok_or(BAD)? {
                if part["type"] != "output_text" {
                    return Err(BAD.into());
                }
                text.push_str(part["text"].as_str().ok_or(BAD)?);
            }
            // TurnMessages is the sole final-answer selector. Preserve every
            // original phase in order, including commentary and partial answers.
            let message = json!({"type":"agentMessage","id":self.id(i as u64),"phase":item["phase"],"text":text});
            if !crate::wire::item(&message) {
                return Err(BAD.into());
            }
            notices.push(self.notice("item/completed", json!({"item":message})));
        }
        notices.push(self.notice(
            "thread/tokenUsage/updated",
            json!({"tokenUsage":{
            "last":breakdown,"total":breakdown,"modelContextWindow":null}}),
        ));
        Ok((response, notices))
    }

    fn reconcile(&self, tools: &ModelToolContract, response: &Value) -> Result<()> {
        let frames = &self.stream.frames;
        tools
            .validate_frames(frames, response)
            .map_err(|_| CONFLICT)?;
        let mut parts = HashMap::new();
        for frame in frames {
            let i = index(frame, "output_index")?;
            let item = response["output"].get(i as usize).ok_or(CONFLICT)?;
            if !frame["item_id"].is_null() && frame["item_id"] != item["id"] {
                return Err(CONFLICT.into());
            }
            match frame["type"].as_str() {
                Some("response.output_item.added" | "response.output_item.done") => {
                    let original = &frame["item"];
                    if original["type"] != item["type"]
                        || ["id", "role", "phase"]
                            .iter()
                            .any(|&key| !original[key].is_null() && original[key] != item[key])
                    {
                        return Err(CONFLICT.into());
                    }
                    // Tool arguments have already been compared as strict JSON
                    // by the authorized contract, not as serialized strings.
                    if frame["type"] == "response.output_item.done"
                        && ((!original["status"].is_null() && original["status"] != "completed")
                            || (original["type"] != "function_call" && original != item))
                    {
                        return Err(CONFLICT.into());
                    }
                }
                Some("response.content_part.done") => {
                    let j = index(frame, "content_index")?;
                    if !frame["part"].is_object()
                        || item["content"].get(j as usize) != frame.get("part")
                    {
                        return Err(CONFLICT.into());
                    }
                }
                Some("response.output_text.delta" | "response.output_text.done") => {
                    let j = index(frame, "content_index")?;
                    let text = item["content"][j as usize]["text"]
                        .as_str()
                        .ok_or(CONFLICT)?;
                    let offset = parts.entry((i, j)).or_insert(0);
                    if item["type"] != "message" {
                        return Err(CONFLICT.into());
                    }
                    if frame["type"] == "response.output_text.done" {
                        if frame["text"] != text {
                            return Err(CONFLICT.into());
                        }
                    } else {
                        let delta = frame["delta"].as_str().ok_or(CONFLICT)?;
                        if !text.get(*offset..).is_some_and(|s| s.starts_with(delta)) {
                            return Err(CONFLICT.into());
                        }
                        *offset += delta.len();
                    }
                }
                _ => {}
            }
        }
        Ok(())
    }
}

fn index(event: &Value, key: &str) -> Result<u64> {
    event
        .get(key)
        .map_or(Ok(0), |v| v.as_u64().ok_or_else(|| CONFLICT.into()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn stream() -> Responses {
        Responses::new("thread", "turn", 2)
    }
    fn contract() -> ModelToolContract {
        ModelToolContract::new(vec!["read".into()], false)
    }
    fn message() -> Value {
        json!({"type":"message","id":"msg","role":"assistant","phase":"final_answer",
          "content":[{"type":"output_text","text":"已"},{"type":"output_text","text":"完成"}]})
    }
    fn call() -> Value {
        json!({"type":"function_call","id":"fc","call_id":"c","name":"mcp__xcmax__read","arguments":"{\"id\":3}"})
    }
    fn complete(item: Value) -> Value {
        json!({"type":"response.completed","response":{"model":"m","id":"r","status":"completed","output":[item],
            "usage":{"input_tokens":4,"output_tokens":3,"input_tokens_details":{"cached_tokens":2},"output_tokens_details":{"reasoning_tokens":1}}}})
    }
    fn started() -> Responses {
        let mut s = stream();
        s.event(json!({"type":"response.created","response":{"model":"m","id":"r"}}))
            .unwrap();
        s
    }

    #[test]
    fn opaque_provider_response_id_is_bounded_and_bound_across_original_frames() {
        let long = "x".repeat(429);
        assert!(!valid_identity(&long));
        assert!(super::super::valid_provider_response_id(&long));
        assert!(super::super::valid_provider_response_id(&"x".repeat(1024)));
        for invalid in [
            "".to_string(),
            " ".to_string(),
            "bad\nid".to_string(),
            "x".repeat(1025),
        ] {
            let mut bad = stream();
            assert_eq!(
                bad.event(json!({"type":"response.created","response":{"model":"m","id":invalid}}))
                    .unwrap_err(),
                "model_identity_missing"
            );
        }
        let mut good = stream();
        good.event(json!({"type":"response.created","response":{"model":"m","id":long}}))
            .unwrap();
        let mut terminal = complete(message());
        terminal["response"]["id"] = json!(long);
        good.event(terminal).unwrap();
        let _ = good.finish(&contract()).unwrap();

        for field in ["id", "model"] {
            let mut mismatch = stream();
            mismatch
                .event(json!({"type":"response.created","response":{"model":"m","id":long}}))
                .unwrap();
            let mut terminal = complete(message());
            terminal["response"]["id"] = json!(long);
            terminal["response"][field] = json!("different");
            assert_eq!(
                mismatch.event(terminal).unwrap_err(),
                "model_response_identity_conflict"
            );
        }
    }

    #[test]
    fn only_public_deltas_precede_the_original_usage_and_assistant_message() {
        let mut s = stream();
        for line in [
            ": heartbeat",
            "",
            "event: response.created",
            "data: {\"response\":",
            "data: {\"model\":\"m\",\"id\":\"r\"}}",
            "",
        ] {
            assert!(s.line(line).unwrap().is_empty());
        }
        assert!(s
            .event(json!({"type":"response.reasoning_text.delta","delta":"private"}))
            .unwrap()
            .is_empty());
        let summary=s.event(json!({"type":"response.reasoning_summary_text.delta","summary_index":1,"delta":"摘要"})).unwrap();
        assert_eq!(summary[0]["method"], "item/reasoning/summaryTextDelta");
        let delta = s
            .event(json!({"type":"response.output_text.delta","item_id":"msg","delta":"已"}))
            .unwrap();
        let mut event = complete(message());
        event["usage"] = event["response"]["usage"].take();
        assert!(s.line(&format!("data: {event}")).unwrap().is_empty());
        assert!(s.line("").unwrap().is_empty());
        let (raw, events) = s.finish(&contract()).unwrap();
        assert_eq!(raw, event["response"]);
        assert_eq!(events[0]["method"], "item/completed");
        let item = &events[0]["params"]["item"];
        assert_eq!(item["id"], delta[0]["params"]["itemId"]);
        assert_eq!(item["text"], "已完成");
        assert_eq!(item["phase"], "final_answer");
        assert_eq!(
            events[1]["params"]["tokenUsage"]["last"],
            json!({
                "inputTokens":4,"outputTokens":3,"totalTokens":7,"cachedInputTokens":2,
                "cacheWriteInputTokens":0,"reasoningOutputTokens":1
            })
        );
    }

    #[test]
    fn tool_and_terminal_must_be_unique_complete_and_consistent() {
        let done = json!({"type":"response.output_item.done","item":call(),"output_index":0});
        let event = complete(call());
        let mut s = started();
        assert!(s.event(done.clone()).unwrap().is_empty());
        assert_eq!(s.finish(&contract()).unwrap_err(), EOF);
        for conflict in [
            "none",
            "arguments",
            "call_id",
            "name",
            "duplicate",
            "identity",
            "partial",
            "usage",
        ] {
            let mut s = started();
            s.event(done.clone()).unwrap();
            let mut last = event.clone();
            let raw = &mut last["response"];
            match conflict {
                "none" => {}
                "duplicate" => {
                    s.event(event.clone()).unwrap();
                }
                "identity" => raw["id"] = json!("another"),
                "partial" => raw["output"][0]["status"] = json!("incomplete"),
                "usage" => raw["usage"]["input_tokens"] = json!(true),
                key => raw["output"][0][key] = json!("{}"),
            }
            let _ = s.event(last);
            let result = s.finish(&contract());
            if conflict == "none" {
                assert_eq!(result.unwrap().0, event["response"]);
            } else {
                assert!(result.is_err(), "{conflict}");
            }
        }
    }

    #[test]
    fn rejection_or_missing_terminal_cannot_be_overwritten() {
        for (frame, code) in [
            (
                json!({"type":"error","error":{"code":"token_invalid","message":"private"}}),
                "token_invalid",
            ),
            (
                json!({"type":"response.incomplete","response":{"id":"r","model":"m","status":"incomplete"}}),
                "model_response_incomplete",
            ),
            (
                complete(
                    json!({"type":"message","role":"assistant","content":[{"type":"refusal"}]}),
                ),
                "model_response_refused",
            ),
        ] {
            let mut s = started();
            assert_eq!(s.event(frame).unwrap_err(), code);
            assert_eq!(s.event(complete(call())).unwrap_err(), code);
            assert_eq!(s.finish(&contract()).unwrap_err(), code);
        }
        let mut s = started();
        assert_eq!(
            s.event(json!({"type":"response.refusal.delta","delta":"no"}))
                .unwrap_err(),
            "model_response_refused"
        );
        assert!(s.event(complete(call())).is_err());
        let mut failed = call();
        failed["status"] = json!("failed");
        for damage in [
            json!({"type":"response.content_part.done","part":{"type":"output_text","text":"forged"}}),
            json!({"type":"response.output_item.done","output_index":0,"item":failed}),
        ] {
            let mut s = started();
            s.event(damage).unwrap();
            s.event(complete(call())).unwrap();
            assert!(s.finish(&contract()).is_err());
        }
        let mut s = started();
        s.line("data: [DONE]").unwrap();
        assert_eq!(s.line("").unwrap_err(), EOF);
        let mut s = started();
        s.event(json!({"type":"response.output_text.delta","delta":"different"}))
            .unwrap();
        s.event(complete(message())).unwrap();
        assert_eq!(s.finish(&contract()).unwrap_err(), CONFLICT);
    }
}
