//! Responses and Chat share one terminal classifier. As in Codex
//! codex-api/src/sse/responses.rs, explicit failure and refusal evidence
//! outranks generated text. XCAGI accounts for usage even on rejected output.
use crate::context::View;

pub fn normal_finish(reason: Option<&str>) -> bool {
    reason.is_some_and(|s| {
        ["stop", "end_turn", "stop_sequence"].iter().any(|v| {
            s.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
                .eq_ignore_ascii_case(v)
        })
    })
}

pub fn incomplete<V: View>(response: &V) -> Result<bool, V::Error> {
    let Some(first) = response.field("choices")?.first()? else {
        return Ok(false);
    };
    let Some(reason) = first.get("finish_reason")? else {
        return Ok(false);
    };
    Ok(!(normal_finish(reason.string())
        || reason.string() == Some("tool_calls")
            && first.field("message")?.field("tool_calls")?.truthy()?))
}

pub fn termination<V: View>(response: &V) -> Result<&'static str, V::Error> {
    let error = response.field("error")?;
    match error.field("code")?.string() {
        Some("rate_limit_exceeded" | "rate_limit_error" | "too_many_requests") => {
            return Ok("rate_limited")
        }
        Some("content_filter" | "content_policy_violation" | "refusal") => return Ok("refused"),
        _ => (),
    }
    let choice = response
        .field("choices")?
        .first()?
        .unwrap_or_else(|| response.null());
    let message = choice.field("message")?;
    let output = response.field("output")?;
    if message.field("refusal")?.truthy()?
        || output.any(|row| {
            row.field("content")?
                .any(|part| Ok(part.field("type")?.string() == Some("refusal")))
        })?
    {
        return Ok("refused");
    }
    let details = response.field("incomplete_details")?;
    let reason = if details.is_object() {
        details.field("reason")?
    } else {
        choice.field("finish_reason")?
    };
    let status = response.field("status")?;
    Ok(match reason.string() {
        Some("length" | "max_tokens" | "max_output_tokens" | "model_length") => "truncated",
        Some("content_filter" | "refusal" | "safety" | "blocked") => "refused",
        _ if matches!(status.string(), Some("failed" | "cancelled")) || error.truthy()? => "failed",
        Some("tool_calls" | "tool_use" | "function_call") => {
            if message.field("tool_calls")?.truthy()? || message.field("function_call")?.truthy()? {
                "tool_calls"
            } else {
                "unknown"
            }
        }
        other if status.string() == Some("completed") || normal_finish(other) => {
            if has_call(&output)? {
                "tool_calls"
            } else {
                "completed"
            }
        }
        _ => "unknown",
    })
}

fn has_call<V: View>(output: &V) -> Result<bool, V::Error> {
    output.any(|item| Ok(item.field("type")?.string() == Some("function_call")))
}

pub type Failure = (&'static str, bool);
/// A failed text-only response may be observed. A failed tool proposal
/// must never pass the release boundary, even with a valid usage receipt.
pub fn completion<V: View>(response: &V) -> Result<Option<Failure>, V::Error> {
    let reason = termination(response)?;
    if response.field("status")?.string() == Some("completed")
        && matches!(reason, "completed" | "tool_calls")
    {
        return Ok(None);
    }
    Ok(Some((reason, has_call(&response.field("output")?)?)))
}

pub fn capabilities<V: View>(body: &V) -> Result<Vec<&'static str>, V::Error> {
    let mut found = Vec::new();
    if matches!(
        body.field("text")?.field("format")?.field("type")?.string(),
        Some("json_schema" | "json_object")
    ) {
        found.push("schema");
    }
    if body.field("tools")?.truthy()? {
        found.push("tools");
    }
    let mut stack = vec![body.clone()];
    while let Some(node) = stack.pop() {
        if node.is_object()
            && matches!(
                node.field("type")?.string(),
                Some("input_image" | "image_url")
            )
        {
            found.push("vision");
            break;
        }
        node.push_children(&mut stack);
    }
    Ok(found)
}

pub const TERMINAL_STATES: [&str; 3] = ["completed", "incomplete", "failed"];
pub fn rejected<'a>(
    status: i32,
    market: bool,
    platform: bool,
    code: &'a str,
    safe: bool,
    (plan, quota, context, schema): (&str, &str, &str, &str),
) -> (Option<&'a str>, bool, &'static str) {
    let definite = (400..500).contains(&status) && status != 408 && !(market && status == 409);
    let retry = if status == 429 { "any" } else { "" };
    let scope = match status {
        403 if market && platform && code == plan && safe => "portable",
        429 if market && code == quota => "portable",
        422 | 429 if market && [quota, context, schema].contains(&code) => retry,
        _ => return (None, definite, retry),
    };
    (Some(code), definite, scope)
}

#[derive(Debug, PartialEq)]
pub enum Accounting {
    Pending,
    AlreadyPosted,
    Post,
}
pub fn settlement(terminal: bool, receipt: bool, usage: bool) -> Accounting {
    if !receipt || !usage {
        Accounting::Pending
    } else if terminal {
        Accounting::AlreadyPosted
    } else {
        Accounting::Post
    }
}

#[cfg(feature = "python")]
pub(crate) use host::{gateway_terminal, model_unsettled, portable_fallback_body, register};
#[cfg(feature = "python")]
mod host;

#[test]
fn a_usage_receipt_does_not_authorize_a_failed_tool_call() {
    use crate::provider::ModelStream;
    use serde_json::{json, Value};
    let mut stream = ModelStream::<Value, String>::new("vendor");
    stream.identify(true).unwrap();
    let kind = "response.function_call_arguments.done";
    stream.stage(kind, true, None).unwrap();
    assert!(stream
        .forward(json!({"type":kind}), 20, None, 1024)
        .unwrap()
        .0
        .is_empty());
    let response = json!({"status":"failed","usage":{"input_tokens":4},
        "output":[{"type":"function_call","name":"read"}]});
    stream.stage("response.failed", false, None).unwrap();
    stream.terminal("response.failed", "failed").unwrap();
    assert_eq!(completion(&&response).unwrap(), Some(("failed", true)));
    assert_eq!(settlement(false, true, true), Accounting::Post);
    assert_eq!(settlement(true, true, true), Accounting::AlreadyPosted);
    assert_eq!(settlement(false, false, true), Accounting::Pending);
    stream
        .verify_tools::<()>(|_| panic!("rejected frames cannot reach tools"))
        .unwrap();
    assert_eq!(
        stream
            .forward(response.clone(), 100, Some(false), 1024)
            .unwrap()
            .0,
        [response]
    );
    assert!(stream.stage("response.completed", false, None).is_err());
}

#[test]
fn plan_replay_requires_explicit_platform_consent() {
    let codes = ("plan", "quota", "capacity", "schema");
    for (market, platform, safe) in [
        (true, true, false),
        (false, true, true),
        (true, false, true),
        (true, true, true),
    ] {
        let (_, definite, scope) = rejected(403, market, platform, "plan", safe, codes);
        assert!(definite);
        assert_eq!(scope == "portable", market && platform && safe);
    }
    assert_eq!(
        rejected(409, true, true, "plan", true, codes),
        (None, false, "")
    );
}
pub trait HistoryItem: crate::outcomes::Receipt + crate::model_tools::CallIds {
    fn valid_scalar(&self) -> bool;
    fn enter(&self, _path: &mut Vec<usize>, _depth: usize) -> Result<(), Self::Error> {
        Ok(())
    }
}

impl HistoryItem for &serde_json::Value {
    fn valid_scalar(&self) -> bool {
        true
    }
}

/// See protocol/src/models.rs. Only self-contained inputs can move to another
/// provider. Keep nested business strings opaque. Pair top-level calls first
/// so unrelated malformed content cannot conceal an orphan output.
pub fn portable<V: HistoryItem>(body: &V) -> Result<bool, V::Error> {
    for key in ["prompt", "conversation", "previous_response_id"] {
        if body.marked(key)? {
            return Ok(false);
        }
    }
    let Some(history) = body.get("input")? else {
        return Ok(true);
    };
    let mut calls = history.set()?;
    let mut outputs = Vec::new();
    if history.any(|item| {
        let kind = item.field("type")?;
        if let Some(name @ ("function_call" | "function_call_output")) = kind.string() {
            let id = item.field("call_id")?;
            if name == "function_call" {
                if id.is_string() {
                    id.seen(&mut calls, true)?;
                }
            } else if id.is_string() {
                outputs.push(id);
            } else {
                return Ok(true);
            }
        }
        Ok(false)
    })? {
        return Ok(false);
    }
    for id in outputs {
        if !id.seen(&mut calls, false)? {
            return Ok(false);
        }
    }
    let mut todo = vec![(history, 0)];
    let mut path = Vec::new();
    while let Some((value, depth)) = todo.pop() {
        if !value.is_list() && !value.is_object() {
            if !value.valid_scalar() {
                return Ok(false);
            }
            continue;
        }
        value.enter(&mut path, depth)?;
        if value.is_object() {
            for key in [
                "encrypted_content",
                "encrypted_function_args",
                "file_id",
                "container_id",
                "approval_request_id",
            ] {
                if value.marked(key)? {
                    return Ok(false);
                }
            }
            let tag = value.field("type")?;
            if tag.is_null() {
                let role = value.field("role")?;
                role.hash_check()?;
                if !matches!(
                    role.string(),
                    Some("system" | "developer" | "user" | "assistant")
                ) || value.get("content")?.is_none()
                {
                    return Ok(false);
                }
            } else {
                if tag.is_list() || tag.is_object() {
                    tag.hash_check()?;
                }
                if !matches!(
                    tag.string(),
                    Some(
                        "message"
                            | "input_text"
                            | "output_text"
                            | "function_call"
                            | "function_call_output"
                            | "refusal"
                    )
                ) {
                    return Ok(false);
                }
            }
        }
        let start = todo.len();
        value.visit_children(|child| todo.push((child, depth + 1)));
        todo[start..].reverse();
    }
    Ok(true)
}

#[test]
fn portable_history_retains_business_strings_and_rejects_provider_state() {
    use serde_json::json;
    let mut body = json!({"input":[{"type":"function_call_output","call_id":"a","output":r#"{"file_id":"local"}"#},{"type":"function_call","call_id":"a"}]});
    assert!(portable(&&body).unwrap());
    body["input"][1]["encrypted_function_args"] = json!("provider");
    assert!(!portable(&&body).unwrap());
    body["input"].as_array_mut().unwrap().pop();
    assert!(!portable(&&body).unwrap());
}

/// Physical retries consume the frozen SQL allowance too. Verify headroom
/// before sampling, including the last independent review slot.
pub const MODEL_CALL_LIMIT: usize = 1000;

#[derive(Debug, PartialEq)]
pub enum SamplingStop {
    Invalid,
    Exhausted(usize),
    ReviewExhausted,
    Reserved,
}

pub fn sampling_limit(
    configured: usize,
    ceiling: usize,
    used: usize,
) -> Result<usize, SamplingStop> {
    if !(1..=MODEL_CALL_LIMIT).contains(&configured) {
        return Err(SamplingStop::Invalid);
    }
    let maximum = configured.min(ceiling.clamp(1, MODEL_CALL_LIMIT));
    maximum
        .checked_sub(used)
        .filter(|n| *n > 0)
        .ok_or(SamplingStop::Exhausted(maximum))
}

pub fn protect_review(
    available: usize,
    reserved: usize,
    verification: bool,
    promised: bool,
) -> Result<(), SamplingStop> {
    match (verification, promised) {
        (true, true) if reserved == 0 => Err(SamplingStop::ReviewExhausted),
        (false, _) if reserved >= available => Err(SamplingStop::Reserved),
        _ => Ok(()),
    }
}

/// Codex drains the outstanding tools before sampling again. SQL rows are
/// unordered and failed routes leave gaps. Only a single continuous sequence
/// of completed samples within this host attempt can authorize the next call.
pub struct SamplingChain<T>(std::collections::BTreeMap<usize, (String, Option<String>, T)>);

impl<T> SamplingChain<T> {
    pub fn new() -> Self {
        Self(Default::default())
    }

    pub fn record(&mut self, ordinal: usize, id: String, parent: Option<String>, data: T) -> bool {
        if ordinal == 0 || id.is_empty() || self.0.contains_key(&ordinal) {
            return false;
        }
        self.0.insert(ordinal, (id, parent, data));
        true
    }

    /// The source ledger is keyed by unique request ID. Neither a dangling
    /// link nor a fork can be repaired by picking the highest ordinal.
    pub fn latest(self, total: usize) -> Result<Option<(String, T)>, &'static str> {
        let mut last = None;
        for (index, (id, parent, data)) in self.0 {
            if index > total || parent.as_ref() != last.as_ref().map(|(key, _)| key) {
                return Err("model_sampling_history_conflict");
            }
            last = Some((id, data));
        }
        Ok(last)
    }
}

impl<T> Default for SamplingChain<T> {
    fn default() -> Self {
        Self::new()
    }
}

#[test]
fn resumed_samples_follow_one_original_chain_and_preserve_final_review() {
    use SamplingStop::*;
    let mut history = SamplingChain::new();
    assert!(history.record(4, "b".into(), Some("a".into()), 2));
    assert!(history.record(1, "a".into(), None, 1));
    assert!(!history.record(1, "c".into(), None, 1));
    assert_eq!(history.latest(4), Ok(Some(("b".into(), 2))));
    for parent in [None, Some("gone"), Some("b")] {
        let mut history = SamplingChain::new();
        assert!(history.record(1, "a".into(), None, ()));
        assert!(history.record(2, "b".into(), parent.map(str::to_owned), ()));
        assert!(history.latest(2).is_err());
    }
    assert_eq!(sampling_limit(6, 4, 4), Err(Exhausted(4)));
    assert_eq!(sampling_limit(4, 9, 3), Ok(1));
    assert_eq!(sampling_limit(1001, 1, 0), Err(Invalid));
    assert_eq!(protect_review(1, 1, false, true), Err(Reserved));
    assert_eq!(protect_review(1, 1, true, true), Ok(()));
    assert_eq!(protect_review(1, 0, true, true), Err(ReviewExhausted));
    assert_eq!(protect_review(1, 0, true, false), Ok(()));
}

/// Codex core/src/session/turn.rs waits for the entire tool batch before
/// sampling again. XCAGI persists only opaque keys, never tool arguments or
/// outputs. The gateway has already validated every proposal and its usage.
#[derive(Debug, PartialEq)]
pub struct ToolBatch(pub Vec<[String; 2]>);

impl ToolBatch {
    fn signature<V: View>(
        row: &V,
        id: &str,
        mut key: impl FnMut(&[&str]) -> Result<String, V::Error>,
    ) -> Result<String, V::Error> {
        key(&[
            id,
            row.field("namespace")?.string().unwrap_or_default(),
            row.field("name")?.string().unwrap_or_default(),
            row.field("arguments")?.string().unwrap_or_default(),
        ])
    }

    pub fn settled<V: View>(
        response: &V,
        mut key: impl FnMut(&[&str]) -> Result<String, V::Error>,
    ) -> Result<Self, V::Error> {
        let mut ids = Vec::new();
        if completion(response)?.is_none() {
            response.field("output")?.any(|item| {
                if item.field("type")?.string() == Some("function_call") {
                    if let Some(id) = item.field("call_id")?.string() {
                        ids.push([key(&[id])?, Self::signature(&item, id, &mut key)?]);
                    }
                }
                Ok(false)
            })?;
        }
        Ok(Self(ids))
    }

    /// Only correlate the current batch. Older history, text inside outputs
    /// and a named host feedback message cannot fill an outstanding call.
    /// Pairing proves transport continuity, never a successful business effect.
    pub fn ready<V: View>(
        &self,
        input: &V,
        mut key: impl FnMut(&[&str]) -> Result<String, V::Error>,
    ) -> Result<bool, V::Error> {
        use std::collections::HashMap;
        if self.0.is_empty() {
            return Ok(true);
        }
        let mut pending: HashMap<_, _> = self
            .0
            .iter()
            .map(|[id, sig]| (id.as_str(), (sig.as_str(), 0u8)))
            .collect();
        if pending.len() != self.0.len() {
            return Ok(false);
        }
        let conflict = input.any(|row| {
            let kind = row.field("type")?;
            if !matches!(
                kind.string(),
                Some("function_call" | "function_call_output")
            ) {
                return Ok(false);
            }
            let id = row.field("call_id")?;
            let Some(id) = id.string() else {
                return Ok(false);
            };
            let Some((signature, state)) = pending.get_mut(key(&[id])?.as_str()) else {
                return Ok(false);
            };
            match (kind.string(), *state) {
                (Some("function_call"), 0)
                    if Self::signature(&row, id, &mut key)? == *signature =>
                {
                    *state = 1
                }
                (Some("function_call_output"), 1) => {
                    let output = row.field("output")?;
                    if !output.is_string() && !output.is_list() {
                        return Ok(true);
                    }
                    *state = 2;
                }
                _ => return Ok(true),
            }
            Ok(false)
        })?;
        Ok(!conflict && pending.values().all(|(_, s)| *s == 2))
    }
}

#[test]
fn a_tool_turn_waits_for_each_original_result_exactly_once() {
    use serde_json::json;
    let response = json!({"status":"completed","output":[{"type":"function_call","call_id":"A","name":"read","arguments":"{}"},{"type":"function_call","call_id":"B","name":"list","arguments":"{}"}]});
    let key = |parts: &[&str]| Ok(parts.join("#"));
    let batch = ToolBatch::settled(&&response, key).unwrap();
    let mut items = json!([{"type":"function_call","call_id":"A","name":"read","arguments":"{}"},{"type":"function_call","call_id":"B","name":"list","arguments":"{}"},
        {"type":"function_call_output","call_id":"B","output":"denied"},{"type":"function_call_output","call_id":"A","output":[]}]);
    assert!(batch.ready(&&items, key).unwrap());
    for change in [
        json!({"type":"function_call_output","call_id":"A"}),
        json!({"type":"function_call_output","call_id":"B","output":"stale"}),
        json!({"type":"message","content":"done"}),
    ] {
        items[3] = change;
        assert!(!batch.ready(&&items, key).unwrap());
    }
    assert!(!batch.ready(&&json!([]), key).unwrap());
    assert!(ToolBatch::settled(
        &&json!({"status":"failed","output":response["output"]}),
        key
    )
    .unwrap()
    .0
    .is_empty());
}
