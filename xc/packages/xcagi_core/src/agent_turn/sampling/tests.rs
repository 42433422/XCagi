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

fn business_calls(rows: Vec<Value>) -> Sampling {
    let mut s = Sampling::open(
        "scope",
        "thread",
        "model",
        "policy",
        json!([{"name":"execute_read","inputSchema":{"type":"object"}},
        {"name":"execute_action","inputSchema":{"type":"object"}}]),
        None,
        &[],
    )
    .unwrap();
    s.begin("turn", Some("read"), None, None, 65536, 2).unwrap();
    operation(&mut s, "sample");
    terminal(&mut s, &Value::Array(rows));
    s.finish().unwrap();
    notice(&mut s, "thread/tokenUsage/updated");
    s
}

fn action(i: u8, params: Value) -> Value {
    let args = json!({"tool_id":"catalog","action":"query","params":params,"call_id":format!("business-{i}")});
    let mut row = call();
    row["id"] = json!(format!("item-{i}"));
    row["call_id"] = json!(format!("call-{i}"));
    row["name"] = json!(if i == 1 {
        "mcp__xcmax__execute_read"
    } else {
        "mcp__xcmax__execute_action"
    });
    row["arguments"] = json!(args.to_string());
    row
}

fn window() -> Sampling {
    let mut s = business_calls((1..=3).map(|i| action(i, json!({"page":i}))).collect());
    assert!(s.has_read_candidates());
    let mut observed = vec![];
    let (kind, start) = s
        .advance_with(2, |name, tool, action, digest| {
            assert_eq!((tool, action, digest), ("catalog", "query", ""));
            observed.push(name.to_owned());
            true
        })
        .unwrap();
    assert_eq!(observed, ["execute_read", "execute_action"]);
    assert_eq!(kind, "notify");
    assert_eq!(start["method"], "item/started");
    assert_eq!(start["params"]["item"]["id"], "call-1");
    assert_eq!(notice(&mut s, "item/started")["item"]["id"], "call-2");
    let commands = operation(&mut s, "mcp_batch");
    assert_eq!(commands.as_array().unwrap().len(), 2);
    assert_eq!(commands[0]["meta"]["callId"], "call-1");
    assert_eq!(commands[1]["meta"]["itemId"], "item-2");
    s
}

#[test]
fn reverse_completion_obeys_slot_and_output_order() {
    let mut s = window();
    s.receipt("call-2", &result(), 22).unwrap();
    assert!(s.checkpoint().is_err());
    s.receipt("call-1", &result(), 11).unwrap();
    for i in 1..=2 {
        let closed = notice(&mut s, "item/completed");
        assert_eq!(closed["item"]["id"], format!("call-{i}"));
        assert_eq!(closed["item"]["durationMs"], i * 11);
    }
    assert_eq!(notice(&mut s, "item/started")["item"]["id"], "call-3");
    operation(&mut s, "mcp");
    s.receipt("call-3", &result(), 33).unwrap();
    notice(&mut s, "item/completed");
    let request = operation(&mut s, "sample");
    for i in 1..=3 {
        assert_eq!(request["input"][i + 3]["call_id"], format!("call-{i}"));
    }
}

#[test]
fn no_partial_or_foreign_batch_continuation() {
    for id in ["business-1", "call-2", "item-1", "call-3"] {
        let mut s = window();
        s.receipt("call-2", &result(), 1).unwrap();
        assert!(s.receipt(id, &result(), 1).is_err());
        assert!(s.advance().is_err());
    }
    let mut s = window();
    s.receipt("call-1", &result(), 1).unwrap();
    assert!(s.advance().is_err());
    assert!(s.receipt("call-2", &result(), 1).is_err());
}

#[test]
fn only_consecutive_distinct_authorized_reads_can_overlap() {
    let first = action(1, json!({"a":true,"b":{"c":1,"d":2}}));
    for reason in [
        "plan",
        "foreign",
        "dependent",
        "duplicate",
        "equivalent",
        "denied",
        "unknown",
        "budget",
        "digest",
        "argtype",
        "batch",
    ] {
        let mut second = action(2, json!({"b":{"d":2,"c":1},"a":true}));
        let mut args: Value = serde_json::from_str(second["arguments"].as_str().unwrap()).unwrap();
        if reason != "equivalent" {
            args["params"] = json!({"page":2});
        }
        match reason {
            "foreign" => args["call_id"] = json!(null),
            "dependent" => args["goal_node_id"] = json!("child"),
            "duplicate" => args["call_id"] = json!("business-1"),
            "denied" => args["action"] = json!("write"),
            "unknown" => args["unknown"] = json!("extra"),
            "digest" => args["schema_digest"] = json!("invalid"),
            "batch" => args["params"] = json!({"original_batch":1}),
            "argtype" => args["params"] = json!([]),
            _ => (),
        }
        second["arguments"] = json!(args.to_string());
        if reason == "plan" {
            second = batch()[0].clone();
        }
        let mut s = business_calls(vec![first.clone(), second, action(3, json!({"page":3}))]);
        assert_eq!(s.has_read_candidates(), reason != "plan");
        let limit = if reason == "budget" { 1 } else { 3 };
        s.advance_with(limit, |_, _, action, _| action == "query")
            .unwrap();
        assert_eq!(
            operation(&mut s, "mcp")["meta"]["callId"],
            "call-1",
            "{reason}"
        );
    }
}

#[test]
fn force_compaction_keeps_auditable_calls_and_rejects_tools() {
    let mut s = dispatch();
    settle(&mut s);
    let reply = json!({"type":"message","role":"assistant","phase":"final_answer",
        "content":[{"type":"output_text","text":"verified step 1"}]});
    terminal(&mut s, &json!([reply]));
    s.finish().unwrap();
    notice(&mut s, "item/completed");
    notice(&mut s, "thread/tokenUsage/updated");
    let saved = operation(&mut s, "checkpoint");
    let request = s.summarize("compact", 65536).unwrap();
    assert_eq!(request["tools"], json!([]));
    assert!(s.checkpoint().is_err());
    terminal(&mut s, &json!([reply]));
    let compacted = s.finish_summary().unwrap();
    assert_eq!(compacted["start"], saved["items"].as_array().unwrap().len());
    let mut resumed = open("scope", Some(compacted)).unwrap();
    resumed
        .begin("resume", Some("continue"), None, None, 65536, 1)
        .unwrap();
    let input = operation(&mut resumed, "sample");
    assert_eq!(input["input"][1]["content"][0]["text"], "verified step 1");
    assert!(!input["input"].to_string().contains("model-call"));
    let mut attack = open("scope", Some(saved)).unwrap();
    attack.summarize("compact", 65536).unwrap();
    terminal(&mut attack, &json!([call()]));
    assert!(attack.finish_summary().is_err());
    assert!(attack.checkpoint().is_err());
}

#[test]
fn native_budget_compacts_only_complete_prior_turn_without_extra_samples() {
    let mut s = open("scope", None).unwrap();
    s.history.inject(&[
        json!({"type":"message","role":"user","content":[{"type":"input_text","text":"old request"}]}),
        json!({"type":"message","role":"assistant","content":[{"type":"output_text","text":"settled answer"}]}),
    ]).unwrap();
    s.begin("turn", Some("new task"), None, None, 65536, 1)
        .unwrap();
    let mut checked = Vec::new();
    let (kind, body) = s
        .advance_with_budget(
            1,
            |_, _, _, _| panic!(),
            |request| {
                let count = request["input"].as_array().unwrap().len();
                checked.push(count);
                Ok(count <= 1)
            },
        )
        .unwrap();
    assert_eq!(kind, "sample");
    assert_eq!(checked, vec![3, 1]);
    assert_eq!(body["input"][0]["content"][0]["text"], "new task");
    assert_eq!(s.remaining, 0);
    assert_eq!(s.index, 1);
    assert_eq!(s.history.snapshot()["start"], 2);
    assert_eq!(
        s.history.snapshot()["items"][0]["content"][0]["text"],
        "old request"
    );
}

#[test]
fn native_budget_refuses_uncompactable_current_goal_before_sampling() {
    let mut s = open("scope", None).unwrap();
    s.begin("turn", Some("new task"), None, None, 65536, 1)
        .unwrap();
    assert_eq!(
        s.advance_with_budget(1, |_, _, _, _| panic!(), |_| Ok(false))
            .unwrap_err(),
        "xiaox_context_limit"
    );
    assert_eq!(s.index, 0);
    assert_eq!(s.history.snapshot()["start"], 0);
    assert!(s.advance().is_err());
}
