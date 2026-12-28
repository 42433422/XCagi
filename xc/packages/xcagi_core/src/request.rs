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
