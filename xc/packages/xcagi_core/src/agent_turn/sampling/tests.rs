//! Feed the public line-oriented API exactly as an HTTP SSE reader does.
use super::Sampling;
use serde_json::{json, Value};

fn open(scope: &str, snapshot: Option<Value>) -> Result<Sampling, String> {
    let tools = json!([{"name":"task_evidence","inputSchema":{"type":"object"}}]);
    Sampling::open(
        scope,
        "thread",
        "model",
        "current policy",
        tools,
        snapshot,
        &[],
    )
}
fn operation(s: &mut Sampling, expected: &str) -> Value {
    let (kind, data) = s.advance().unwrap();
    assert_eq!(kind, expected);
    data
}
fn notice(s: &mut Sampling, method: &str) -> Value {
    let event = operation(s, "notify");
    assert_eq!(event["method"], method);
    assert_eq!(event["params"]["threadId"], "thread");
    assert_eq!(event["params"]["turnId"], "turn");
    event["params"].clone()
}
fn begin() -> Sampling {
    let mut s = open("scope", None).unwrap();
    s.begin("turn", Some("核实原回执"), None, None, 65536, 2)
        .unwrap();
    let request = operation(&mut s, "sample");
    assert_eq!(request["tools"][0]["name"], "mcp__xcmax__task_evidence");
    assert_eq!(request["tools"][1]["name"], "update_plan");
    s
}
fn event(s: &mut Sampling, record: Value) {
    let kind = record["type"].as_str().unwrap();
    for line in format!("event: {kind}\ndata: {record}\n\n").lines() {
        assert!(s.line(line).unwrap().is_empty());
    }
}

fn call() -> Value {
    json!({"type":"function_call","name":"mcp__xcmax__task_evidence","id":"item",
        "call_id":"model-call","arguments":r#"{"call_id":"business-call"}"#,"status":"completed"})
}
fn proposed(s: &mut Sampling) {
    event(
        s,
        json!({"type":"response.created","response":{"model":"model","id":"r","status":"in_progress"}}),
    );
    let mut first = call();
    first["arguments"] = json!("");
    first["status"] = json!("in_progress");
    event(
        s,
        json!({"type":"response.output_item.added","output_index":1,"item":first}),
    );
    for delta in [r#"{"call_id":"#, r#""business-call"}"#] {
        event(
            s,
            json!({"type":"response.function_call_arguments.delta","output_index":1,"item_id":"item","delta":delta}),
        );
    }
    event(
        s,
        json!({"type":"response.output_item.done","output_index":1,"item":call()}),
    );
}
fn batch() -> Value {
    json!([{"type":"function_call","id":"plan","name":"update_plan","call_id":"plan-call",
        "arguments":r#"{"plan":[{"step":"核实","status":"in_progress"}]}"#},call()])
}
fn terminal(s: &mut Sampling, output: &Value) {
    event(
        s,
        json!({"type":"response.completed","response":{"status":"completed","model":"model",
        "id":"r","output":output,"usage":{"input_tokens":9,"output_tokens":3}}}),
    );
    assert!(s.line("data: [DONE]").unwrap().is_empty());
    assert!(s.line("").unwrap().is_empty());
}
fn dispatch() -> Sampling {
    let mut s = begin();
    proposed(&mut s);
    terminal(&mut s, &batch());
    assert!(s.checkpoint().is_err());
    s.finish().unwrap();
    let usage = notice(&mut s, "thread/tokenUsage/updated");
    assert_eq!(usage["tokenUsage"]["last"]["totalTokens"], 12);
    let plan = notice(&mut s, "turn/plan/updated");
    assert_eq!(plan["plan"][0]["status"], "inProgress");
    let start = notice(&mut s, "item/started");
    assert_eq!(start["item"]["server"], "xcmax");
    assert_eq!(start["item"]["status"], "inProgress");
    let command = operation(&mut s, "mcp");
    assert_eq!(command["name"], "task_evidence");
    assert_eq!(command["meta"]["itemId"], "item");
    assert_eq!(command["meta"]["callId"], "model-call");
    assert_eq!(command["arguments"]["call_id"], "business-call");
    assert_eq!(command["arguments"], start["item"]["arguments"]);
    s
}
fn result() -> Value {
    json!({"content":[{"type":"text","text":"received"}],"structuredContent":{"success":true},"isError":false})
}
fn settle(s: &mut Sampling) {
    s.receipt("model-call", &result(), 7).unwrap();
    let params = notice(s, "item/completed");
    assert_eq!(params["item"]["status"], "completed");
    assert_eq!(
        params["item"]["result"]["structuredContent"]["success"],
        true
    );
    let next = operation(s, "sample");
    let input = next["input"].as_array().unwrap();
    assert_eq!(input[1..3], batch().as_array().unwrap()[..]);
    assert_eq!(
        input[3],
        json!({"type":"function_call_output","call_id":"plan-call","output":"Plan updated"})
    );
    assert_eq!(input[4]["type"], "function_call_output");
    assert_eq!(input[4]["call_id"], "model-call");
    assert!(input[4]["output"]
        .as_str()
        .unwrap()
        .ends_with(r#"{"success":true}"#));
}

#[test]
fn plan_and_mcp_finish_before_resampling_and_restoring() {
    let mut s = dispatch();
    settle(&mut s);
    let answer = json!({"type":"message","id":"final","role":"assistant","phase":"final_answer",
        "content":[{"type":"output_text","text":"已核实"}]});
    terminal(&mut s, &json!([answer]));
    s.finish().unwrap();
    assert_eq!(notice(&mut s, "item/completed")["item"]["text"], "已核实");
    notice(&mut s, "thread/tokenUsage/updated");
    let saved = operation(&mut s, "checkpoint");
    drop(s);
    assert!(open("foreign", Some(saved.clone())).is_err());
    let mut resumed = open("scope", Some(saved.clone())).unwrap();
    assert_eq!(resumed.checkpoint().unwrap(), saved);
    resumed
        .begin("next", Some("继续"), None, None, 65536, 1)
        .unwrap();
    let request = operation(&mut resumed, "sample");
    let input = request["input"].as_array().unwrap();
    assert_eq!(
        input[..input.len() - 1],
        saved["items"].as_array().unwrap()[..]
    );
    // A fresh process must still reject an old provider item under a new call ID.
    let mut repeated = call();
    repeated["call_id"] = json!("different-call");
    terminal(&mut resumed, &json!([repeated]));
    assert!(resumed.finish().is_err());
    assert!(resumed.advance().is_err());
}

#[test]
fn foreign_receipt_or_second_dispatch_stops_the_session() {
    for id in ["business-call", "item", "other"] {
        let mut s = dispatch();
        assert!(s.receipt(id, &result(), 1).is_err());
        assert!(s.advance().is_err());
    }
    let mut s = dispatch();
    assert!(s.advance().is_err());
    assert!(s.receipt("model-call", &result(), 0).is_err());
    let mut s = dispatch();
    s.receipt("model-call", &result(), 0).unwrap();
    assert!(s.receipt("model-call", &result(), 0).is_err());
}

#[test]
fn settled_call_is_not_dispatched_again_after_resampling() {
    let mut s = dispatch();
    settle(&mut s);
    let mut repeated = call();
    repeated["id"] = json!("another-item");
    terminal(&mut s, &json!([repeated]));
    assert!(s.finish().is_err());
    assert!(s.advance().is_err());
}

#[test]
fn partial_or_conflicting_output_never_reaches_dispatch() {
    for failure in ["truncated", "unterminated", "conflict", "duplicate"] {
        let mut s = begin();
        proposed(&mut s);
        match failure {
            "truncated" => (),
            "unterminated" => assert!(s
                .line("data: {\"type\":\"response.completed\"")
                .unwrap()
                .is_empty()),
            _ => {
                let mut output = batch();
                if failure == "conflict" {
                    output[1]["arguments"] = json!("{}");
                } else {
                    output[0]["call_id"] = json!("model-call");
                }
                terminal(&mut s, &output);
            }
        }
        assert!(s.finish().is_err(), "{failure}");
        assert!(s.advance().is_err());
        assert!(s.checkpoint().is_err());
    }
}
