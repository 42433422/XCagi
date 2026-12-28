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
    fn valid_scalar(&self) -> bool {
        true
    }
    fn enter(&self, _path: &mut Vec<usize>, _depth: usize) -> Result<(), Self::Error> {
        Ok(())
    }
}

impl HistoryItem for &serde_json::Value {}

/// See protocol/src/models.rs. Only self-contained inputs can move to another
/// provider. Keep nested business strings opaque. Pair top-level calls first
/// so unrelated malformed content cannot conceal an orphan output.
pub fn portable<V: HistoryItem>(body: &V) -> Result<bool, V::Error> {
    let marked = |field: Option<V>| field.map_or(Ok(false), |v| v.truthy());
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
        let kind = item.get("type")?;
        if let Some(name @ ("function_call" | "function_call_output")) =
            kind.as_ref().and_then(View::string)
        {
            let id = item.field("call_id")?;
            if !id.is_string() {
                return Ok(name == "function_call_output");
            }
            if name == "function_call" {
                id.seen(&mut calls, true)?;
            } else {
                outputs.push(id);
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
        let object = value.is_object();
        if !object && !value.is_list() {
            if value.valid_scalar() {
                continue;
            }
            return Ok(false);
        }
        value.enter(&mut path, depth)?;
        if object {
            if marked(value.get("encrypted_content")?)?
                || marked(value.get("encrypted_function_args")?)?
                || marked(value.get("file_id")?)?
                || marked(value.get("container_id")?)?
                || marked(value.get("approval_request_id")?)?
            {
                return Ok(false);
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
                match tag.string() {
                    Some(
                        "message"
                        | "input_text"
                        | "output_text"
                        | "function_call"
                        | "function_call_output"
                        | "refusal",
                    ) => {}
                    _ => return Ok(false),
                }
            }
        }
        let start = todo.len();
        value.visit_children(|child| {
            if !child.is_string() {
                todo.push((child, depth + 1));
            }
        });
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

/// As in Codex model-provider-info, separate stream and connection waits.
/// The task deadline still bounds all attempts together.
#[cfg_attr(feature = "python", pyo3::pyfunction(signature = (value, phase=None)))]
pub fn model_wait_seconds(value: f64, phase: Option<(&str, f64)>) -> f64 {
    let Some((name, request)) = phase else {
        return if value.is_finite() {
            value.clamp(30., 600.)
        } else {
            300.
        };
    };
    match name {
        _ if value.is_finite() && value > 0. => value.clamp(0.1, 600.),
        "connect" | "pool" | "write" => 15.,
        "cleanup" => 2.,
        _ => request,
    }
}

/// A single actor cannot take the last shared slot unless capacity is one.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn model_gate_limits(
    global: usize,
    route: usize,
    actor: usize,
    threshold: usize,
    cooldown: f64,
) -> (usize, usize, usize, usize, f64) {
    let global = global.clamp(1, 1000);
    let route = route.clamp(1, global);
    let actor = actor.min(route - 1).max(1);
    let cooldown = if cooldown.is_nan() {
        600.
    } else {
        cooldown.clamp(1., 600.)
    };
    (global, route, actor, threshold.clamp(1, 100), cooldown)
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn model_rate_limits(actor: usize, tenant: usize) -> (usize, usize) {
    (actor.clamp(1, 600), tenant.clamp(1, 10000))
}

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

/// Only portable text can use its serialized UTF-8 byte count as an upper
/// bound. Unmeasured provider state needs the entire qualified route window.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn remediation_budget(
    window: usize,
    output: usize,
    available: usize,
    prompt: Option<usize>,
) -> Option<(usize, usize)> {
    if let Some(bytes) = prompt.filter(|n| *n < available) {
        let allowed = output.min(available - bytes);
        Some((window.min(bytes + allowed), allowed))
    } else {
        (window <= available).then_some((window, output))
    }
}

/// The original turn owns both the verification slot and its reserved cost.
/// Recheck against the live grant inside the host CAS as well as at ingress.
pub fn verification_scope<V: View>(
    metadata: &V,
    job: &str,
    expected: &str,
    body: &V,
) -> Result<Option<(u16, &'static str)>, V::Error> {
    if job.is_empty() && !metadata.field("active_phase")?.equals("verification")? {
        return Ok(None);
    }
    Ok(if job.is_empty() || job != expected {
        Some((
            403,
            "Model request is not bound to the host verification task",
        ))
    } else if body.field("tools")?.truthy()? {
        Some((400, "Independent verification must be a tool-free request"))
    } else {
        None
    })
}

/// Do not debit child commitments or the review reserve a second time.
/// Return the new amount held by this run and the total required headroom.
pub fn sample_cost<U: crate::cost::Units>(
    held: &U,
    children: &U,
    reserve: &U,
    review: &U,
    verification: bool,
) -> Result<(U, U), U::Error> {
    let next = held.plus(reserve)?;
    let mut required = next.plus(children)?;
    if !verification {
        required = required.plus(review)?;
    }
    Ok((next, required))
}

/// A detached platform reread is only valid against its exact SQL snapshot.
/// Live streaming has no detached snapshot and uses the active host lease.
pub fn original_request<V: View>(
    metadata: &V,
    current: &V,
    expected: &V,
) -> Result<bool, V::Error> {
    Ok(expected.is_null()
        || (current.is_object()
            && !metadata.field("coordinator_active")?.truthy()?
            && current.same(expected)?))
}

/// A retry hint on a missing record cannot fence an earlier in-flight POST.
/// The only retry proof is the failure of that exact request with retry_safe=true.
pub fn receipt_status<V: View>(row: &V, key: &str) -> Result<(&'static str, bool), V::Error> {
    if !row.is_object() {
        return Ok(("invalid_response", false));
    }
    if row.field("client_request_id")?.string() != Some(key) {
        return Ok(("identity_mismatch", false));
    }
    Ok(match row.field("state")?.string() {
        Some("completed") => ("completed", false),
        Some("processing") => ("processing", false),
        Some("settling") => ("settling", false),
        Some("not_found") => ("not_found", false),
        Some("receipt_missing") => ("receipt_missing", false),
        Some("failed") => ("failed", row.field("retry_safe")?.is_true()),
        _ => ("terminal_unverified", false),
    })
}

/// Only the original marketplace request may be polled. A posted inventory
/// charge can recover its missing response, never another charge or rejection.
pub fn receipt_due<V: crate::outcomes::Receipt>(
    key: &str,
    call: &V,
    due: impl FnOnce(V) -> Result<bool, V::Error>,
) -> Result<Option<bool>, V::Error> {
    if !(8..=128).contains(&key.len())
        || !key
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.:-".contains(&c))
        || !call.field("gateway_kind")?.equals("market")?
    {
        return Ok(None);
    }
    let repair = crate::goal_admission::missing_inventory(call)?;
    if !repair && !matches!(call.field("state")?.string(), Some("reserved" | "unknown")) {
        return Ok(None);
    }
    if let Some(at) = call.get("reconciliation_after")? {
        if !due(at)? {
            return Ok(None);
        }
    }
    Ok(Some(repair))
}

/// Reserve one poll or schedule a changed pending state under the same SQL CAS.
pub fn poll_delay<V: View>(
    metadata: &V,
    call: &V,
    expected: &V,
    next: Option<&str>,
) -> Result<Option<u16>, V::Error> {
    if !expected.is_object() || !original_request(metadata, call, expected)? {
        return Ok(None);
    }
    let current = call.field("gateway_receipt_state")?;
    if let Some(state) = next {
        if !matches!(call.field("state")?.string(), Some("reserved" | "unknown"))
            || current.string() == Some(state)
        {
            return Ok(None);
        }
    }
    Ok(Some(
        if next.or(current.string()) == Some("receipt_missing") {
            300
        } else {
            30
        },
    ))
}

#[test]
fn verification_budget_and_late_receipts_stay_with_the_original_request() {
    use serde_json::json;
    let meta = json!({"active_phase":"verification"});
    let body = json!({"tools":[]});
    let reject = |job, input: &serde_json::Value| {
        verification_scope(&&meta, job, "job", &input)
            .unwrap()
            .map(|(code, _)| code)
    };
    assert_eq!(reject("", &body), Some(403));
    assert_eq!(reject("other", &body), Some(403));
    assert_eq!(reject("job", &json!({"tools":[{}]})), Some(400));
    assert_eq!(reject("job", &body), None);
    assert_eq!(sample_cost(&10u128, &5, &3, &7, false), Ok((13, 25)));
    assert_eq!(sample_cost(&10u128, &5, &3, &7, true), Ok((13, 18)));
    assert!(sample_cost(&u128::MAX, &0, &1, &0, true).is_err());
    assert_eq!(
        remediation_budget(8000, 4000, 4000, Some(15)),
        Some((4000, 3985))
    );
    assert_eq!(remediation_budget(8000, 4000, 4000, Some(4000)), None);
    assert_eq!(remediation_budget(8000, 4000, 7999, None), None);
    assert_eq!(
        remediation_budget(8000, 4000, 8000, None),
        Some((8000, 4000))
    );
    let mut proof = json!({"client_request_id":"req","state":"not_found","retry_safe":true});
    assert_eq!(
        receipt_status(&&proof, "req").unwrap(),
        ("not_found", false)
    );
    proof["state"] = "failed".into();
    assert_eq!(receipt_status(&&proof, "req").unwrap(), ("failed", true));
    assert_eq!(
        receipt_status(&&proof, "other").unwrap(),
        ("identity_mismatch", false)
    );
    let call = json!({"state":"unknown","attempt":2,"gateway_kind":"market"});
    assert_eq!(
        receipt_due("req-0001", &&call, |_| unreachable!()).unwrap(),
        Some(false)
    );
    assert_eq!(
        receipt_due("req/0001", &&call, |_| unreachable!()).unwrap(),
        None
    );
    assert_eq!(
        poll_delay(&&meta, &&call, &&call, Some("receipt_missing")).unwrap(),
        Some(300)
    );
    assert_eq!(
        poll_delay(&&meta, &&call, &&json!({"attempt":1}), None).unwrap(),
        None
    );
    assert!(original_request(&&meta, &&call, &&call).unwrap());
    assert!(!original_request(&&meta, &&call, &&json!({"state":"unknown","attempt":1})).unwrap());
    assert!(!original_request(&&json!({"coordinator_active":true}), &&call, &&call).unwrap());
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
        key: impl FnMut(&[&str]) -> Result<String, V::Error>,
    ) -> Result<Self, V::Error> {
        Self::issue(response, key, |_, _, _| Ok(()))
    }

    /// Issue business dispatch authority only for MCP proposals. Workspace
    /// and local calls never acquire an employee or Mod capability.
    pub fn issue<V: View>(
        response: &V,
        mut key: impl FnMut(&[&str]) -> Result<String, V::Error>,
        mut issue: impl FnMut(&str, &str, &V) -> Result<(), V::Error>,
    ) -> Result<Self, V::Error> {
        let mut ids = Vec::new();
        if completion(response)?.is_none() {
            response.field("output")?.any(|item| {
                if item.field("type")?.string() == Some("function_call") {
                    if let Some(id) = item.field("call_id")?.string() {
                        let token = key(&[id])?;
                        let namespace = item.field("namespace")?;
                        let name = item.field("name")?;
                        if let Some(tool) = crate::model_tools::mcp_name(
                            namespace.string().unwrap_or_default(),
                            name.string().unwrap_or_default(),
                        ) {
                            issue(&token, tool, &item)?;
                        }
                        ids.push([token, Self::signature(&item, id, &mut key)?]);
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

/// Codex core/src/mcp_tool_call.rs emits callId independently of the
/// business call_id in arguments. The latter never selects a proposal.
/// MCP may precede turn/start acknowledgement, but never thread admission.
pub fn dispatch_id<V: View>(
    meta: &V,
    thread: &str,
    turn: &str,
) -> Result<Option<String>, V::Error> {
    let detail = meta.field("x-codex-turn-metadata")?;
    if thread.is_empty()
        || meta.field("threadId")?.string() != Some(thread)
        || detail.field("thread_id")?.string() != Some(thread)
        || (!turn.is_empty() && detail.field("turn_id")?.string() != Some(turn))
    {
        return Ok(None);
    }
    Ok(meta
        .field("callId")?
        .string()
        .filter(|s| !s.is_empty())
        .map(str::to_owned))
}

#[test]
fn only_mcp_proposals_belong_to_the_bound_host() {
    use serde_json::json;
    let response = json!({"status":"completed","output":[
        {"type":"function_call","name":"update_plan","call_id":"a"},
        {"type":"function_call","name":"exec_command","call_id":"b"},
        {"type":"function_call","name":"mcp__xcmax__execute_action","call_id":"c"},
        {"type":"function_call","namespace":"mcp__xcmax","name":"execute_read","call_id":"d"}]});
    let mut issued = Vec::new();
    let all = ToolBatch::issue(
        &&response,
        |keys| Ok(keys.join("#")),
        |id, name, _| {
            issued.push(format!("{id}:{name}"));
            Ok(())
        },
    )
    .unwrap();
    assert_eq!(all.0.len(), 4);
    assert_eq!(issued, ["c:execute_action", "d:execute_read"]);
    let meta = json!({"callId":"d","threadId":"t","x-codex-turn-metadata":{"thread_id":"t","turn_id":"u"}});
    assert_eq!(dispatch_id(&&meta, "t", "").unwrap().as_deref(), Some("d"));
    assert_eq!(dispatch_id(&&meta, "t", "u").unwrap().as_deref(), Some("d"));
    assert!(dispatch_id(&&meta, "t", "v").unwrap().is_none());
    assert!(dispatch_id(&&meta, "other", "u").unwrap().is_none());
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
