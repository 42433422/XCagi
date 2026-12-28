//! Codex 0.171.0 tools/handlers/plan.rs, protocol/plan_tool.rs, mcp_tool_call.rs
//! and app-server-protocol/thread_history.rs. These are proposals only. The
//! provider settlement and the one-shot SQL grant belong to the original host.
use super::{arguments, mcp_name, Arg, ModelToolContract, Result, ToolError::*};
use crate::{lifecycle::valid_identity, request::completion, schema::object};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ToolKind {
    Mcp,
    Plan,
    Workspace,
}

pub struct ModelCall {
    pub kind: ToolKind,
    pub thread_id: String,
    pub turn_id: String,
    pub call_id: String,
    pub item_id: String,
    pub name: String,
    pub arguments: String,
    pub(crate) parsed: Value,
}

impl Arg {
    // Never round a large integer into a float when generating lifecycle facts.
    fn json(self) -> Result<Value> {
        Ok(match self {
            Self::Literal(raw) => {
                let value: Value = serde_json::from_str(&raw).map_err(|_| Arguments)?;
                if value.is_f64() {
                    return Err(Arguments);
                }
                value
            }
            Self::Float(bits) => json!(f64::from_bits(bits)),
            Self::Text(text) => Value::String(text),
            Self::Array(rows) => {
                Value::Array(rows.into_iter().map(Self::json).collect::<Result<_>>()?)
            }
            Self::Object(fields) => Value::Object(
                fields
                    .into_iter()
                    .map(|(k, v)| Ok((k, v.json()?)))
                    .collect::<Result<_>>()?,
            ),
        })
    }
}

impl ModelToolContract {
    /// Only call after the host's usage and settlement transaction. No callback
    /// or partial result escapes while a later proposal can still invalidate it.
    pub fn settled_calls(
        &self,
        thread: &str,
        turn: &str,
        terminal: &Value,
    ) -> Result<Vec<ModelCall>> {
        if !valid_identity(thread) || !valid_identity(turn) {
            return Err(Identity);
        }
        if completion(&terminal)?.is_some() || !terminal["output"].is_array() {
            return Err(Response);
        }
        let mut calls = Vec::new();
        Self::response(
            &terminal,
            |row| self.check(row),
            |row, raw| {
                if !row["status"].is_null() && row["status"] != "completed" {
                    return Err(Response);
                }
                let call = row["call_id"].as_str().ok_or(Identity)?;
                let name = row["name"].as_str().ok_or(Identity)?;
                let (kind, name) =
                    match mcp_name(row["namespace"].as_str().unwrap_or_default(), name) {
                        Some(tool) => (ToolKind::Mcp, tool),
                        None if name == "update_plan" => (ToolKind::Plan, name),
                        None => (ToolKind::Workspace, name),
                    };
                let parsed = arguments(&[*raw])?;
                calls.push(ModelCall {
                    kind,
                    thread_id: thread.into(),
                    turn_id: turn.into(),
                    call_id: call.into(),
                    item_id: row["id"].as_str().unwrap_or(call).into(),
                    name: name.into(),
                    arguments: raw.as_str().ok_or(Arguments)?.into(),
                    parsed: if kind != ToolKind::Plan {
                        parsed.json()?
                    } else {
                        Value::Null
                    },
                });
                Ok(())
            },
        )?;
        Ok(calls)
    }
}

impl ModelCall {
    /// The provider item ID authenticates the proposal. Codex lifecycle events
    /// use its call ID. The business call_id inside arguments is never either.
    pub fn metadata(&self) -> Value {
        json!({"threadId":self.thread_id,"turnId":self.turn_id,"callId":self.call_id,"itemId":self.item_id,
            "x-codex-turn-metadata":{"thread_id":self.thread_id,"turn_id":self.turn_id}})
    }
    fn response(&self, output: Value) -> Value {
        json!({"type":"function_call_output","call_id":self.call_id,"output":output})
    }
    pub fn output(&self, text: &str) -> Value {
        self.response(Value::String(text.into()))
    }

    // app-server-protocol/src/protocol/item_builders.rs. Proposals supply
    // only the command. Status, output and process identity come from the host.
    fn workspace_item(&self, status: &str, reply: &Value, duration: Option<i64>) -> Value {
        let item = if self.name == "exec_command" && crate::workspace::patch(&self.parsed).is_some()
        {
            json!({"type":"fileChange","id":self.call_id,"status":status,"changes":[]})
        } else {
            let cwd = reply["cwd"]
                .as_str()
                .or_else(|| self.parsed["workdir"].as_str())
                .unwrap_or(".");
            let source = if self.name == "write_stdin" {
                "unifiedExecInteraction"
            } else {
                "unifiedExecStartup"
            };
            json!({"type":"commandExecution","id":self.call_id,"status":status,"source":source,
                "command":self.parsed["cmd"].as_str().unwrap_or(&self.name),"cwd":cwd,
                "commandActions":[],"aggregatedOutput":reply["output"],"exitCode":reply["exitCode"],
                "processId":reply["processId"],"durationMs":duration})
        };
        json!({"threadId":self.thread_id,"turnId":self.turn_id,"item":item})
    }

    pub(crate) fn started(&self) -> Result<Value> {
        if self.kind == ToolKind::Workspace {
            Ok(self.workspace_item("inProgress", &Value::Null, None))
        } else {
            self.mcp_started()
        }
    }

    pub(crate) fn completed(&self, reply: &Value, duration_ms: u64) -> Result<(Value, Value)> {
        if self.kind != ToolKind::Workspace {
            return self.mcp_completed(reply, duration_ms);
        }
        let Some(status @ ("completed" | "failed" | "declined")) = reply["status"].as_str() else {
            return Err(Response);
        };
        let output = reply["output"].as_str().ok_or(Response)?;
        if !reply["cwd"].is_string()
            || !reply
                .get("exitCode")
                .is_some_and(|v| v.is_null() || v.is_i64())
            || !matches!(reply.get("processId"), Some(Value::String(_) | Value::Null))
        {
            return Err(Response);
        }
        let item = self.workspace_item(status, reply, i64::try_from(duration_ms).ok());
        Ok((item, self.output(output)))
    }

    fn item(&self, status: &str, result: Value, duration: Option<i64>) -> Result<Value> {
        if self.kind != ToolKind::Mcp {
            return Err(Conflict);
        }
        Ok(json!({"threadId":self.thread_id,"turnId":self.turn_id,
            "item":{"type":"mcpToolCall","server":"xcmax","tool":self.name,"arguments":self.parsed,
                "id":self.call_id,"status":status,"result":result,"error":null,"durationMs":duration}}))
    }
    pub fn mcp_started(&self) -> Result<Value> {
        self.item("inProgress", Value::Null, None)
    }

    /// Accept a raw CallToolResult, not the business object inside its content.
    pub fn mcp_completed(&self, reply: &Value, duration_ms: u64) -> Result<(Value, Value)> {
        let blocks = reply["content"].as_array().ok_or(Response)?;
        let status = match reply.get("isError") {
            Some(Value::Bool(true)) => "failed",
            None | Some(Value::Bool(false)) => "completed",
            _ => return Err(Response),
        };
        let structured = &reply["structuredContent"];
        let result =
            json!({"content":blocks,"structuredContent":structured,"_meta":reply["_meta"]});
        let completed = self.item(status, result, i64::try_from(duration_ms).ok())?;
        let header = format!(
            "Wall time: {:.4} seconds\nOutput:",
            duration_ms as f64 / 1000.
        );
        let output = if !structured.is_null() && !blocks.iter().any(encrypted) {
            self.output(&format!("{header}\n{structured}"))
        } else {
            let mut output = vec![json!({"type":"input_text","text":header})];
            for block in blocks {
                output.push(content(block)?);
            }
            self.response(Value::Array(output))
        };
        Ok((completed, output))
    }

    /// Invalid checklist arguments are a tool error for the model. They
    /// cannot change the actual plan or be confused with an execution receipt.
    pub fn plan_update(&self) -> Result<(Option<Value>, Value)> {
        if self.kind != ToolKind::Plan {
            return Err(Conflict);
        }
        match serde_json::from_str::<UpdatePlan>(&self.arguments) {
            Ok(plan) => Ok((
                Some(json!({"threadId":self.thread_id,"turnId":self.turn_id,
                "explanation":plan.explanation,"plan":plan.plan})),
                self.output("Plan updated"),
            )),
            Err(e) => Ok((
                None,
                self.output(&format!("failed to parse function arguments: {e}")),
            )),
        }
    }
}

fn encrypted(block: &Value) -> bool {
    block["type"] == "text" && block["_meta"]["codex/encryptedContent"] == true
}

// protocol/src/models/mcp_content.rs. Internal metadata does not enter model
// history. For media keep inline data URLs and never load an external URL.
fn content(block: &Value) -> Result<Value> {
    Ok(match block["type"].as_str() {
        Some("text") => {
            let text = block["text"].as_str().ok_or(Response)?;
            if encrypted(block) {
                json!({"type":"encrypted_content","encrypted_content":text})
            } else {
                json!({"type":"input_text","text":text})
            }
        }
        Some(kind @ ("image" | "audio")) => {
            let data = block["data"].as_str().ok_or(Response)?;
            let mime = block["mimeType"]
                .as_str()
                .unwrap_or("application/octet-stream");
            let url = if data
                .get(..5)
                .is_some_and(|s| s.eq_ignore_ascii_case("data:"))
            {
                data.to_owned()
            } else {
                format!("data:{mime};base64,{data}")
            };
            if kind == "audio" {
                json!({"type":"input_audio","audio_url":url})
            } else {
                json!({"type":"input_image","image_url":url,"detail":"high"})
            }
        }
        Some("resource_link" | "resource") => json!({"type":"input_text","text":block.to_string()}),
        _ => return Err(Response),
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct UpdatePlan {
    explanation: Option<String>,
    plan: Vec<PlanStep>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct PlanStep {
    step: String,
    status: StepStatus,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all(deserialize = "snake_case", serialize = "camelCase"))]
enum StepStatus {
    Pending,
    InProgress,
    Completed,
}

pub fn plan_tool() -> Value {
    let mut step = object(
        &["step", "status"],
        json!({"step":"string","status":{"type":"string","enum":["pending","in_progress","completed"]}}),
    );
    step["additionalProperties"] = json!(false);
    let mut parameters = object(
        &["plan"],
        json!({"explanation":"string","plan":{"type":"array","items":step}}),
    );
    parameters["additionalProperties"] = json!(false);
    json!({"type":"function","name":"update_plan","strict":false,"parameters":parameters,
        "description":"Updates the task plan. Provide an optional explanation and a list of plan items, each with a step and status. At most one step can be in_progress at a time."})
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::request::{dispatch_id, ToolBatch};

    fn terminal() -> Value {
        json!({"status":"completed","output":[
            {"type":"reasoning"},
            {"type":"function_call","call_id":"p","name":"update_plan","arguments":r#"{"plan":[{"step":"read","status":"in_progress"}]}"#},
            {"type":"function_call","id":"provider","call_id":"wire","namespace":"mcp__xcmax","name":"read",
                "arguments":r#"{"call_id":"business", "amount":9007199254740993}"#},
            {"type":"function_call","call_id":"f","name":"mcp__xcmax__read","arguments":"{}"}
        ]})
    }
    fn calls(response: &Value) -> Result<Vec<ModelCall>> {
        ModelToolContract::new(vec!["read".into()], false).settled_calls("t", "u", response)
    }

    #[test]
    fn only_a_complete_bound_batch_can_issue_calls() {
        let mut response = terminal();
        for bad in [
            json!({"status":"in_progress"}),
            json!({"name":"exec_command"}),
            json!({"call_id":"p"}),
            json!({"id":"provider"}),
            json!({"arguments":r#"{"k":0,"\u006b":1}"#}),
            json!({"arguments":r#"{"n":123456789012345678901234567890}"#}),
        ] {
            let mut malformed = response.clone();
            malformed["output"][3]
                .as_object_mut()
                .unwrap()
                .extend(bad.as_object().unwrap().clone());
            assert!(calls(&malformed).is_err());
        }
        response["status"] = json!("failed");
        assert!(calls(&response).is_err());
        response["status"] = json!("completed");
        response["output"][0] = json!({"type":"message","content":[{"type":"refusal"}]});
        assert!(calls(&response).is_err());
    }

    #[test]
    fn mcp_and_plan_round_trip_original_sampling_identity() {
        let mut response = terminal();
        let batch = calls(&response).unwrap();
        assert_eq!(
            batch.iter().map(|c| c.call_id.as_str()).collect::<Vec<_>>(),
            ["p", "wire", "f"]
        );
        let (plan, ack) = batch[0].plan_update().unwrap();
        assert_eq!(plan.unwrap()["plan"][0]["status"], "inProgress");
        assert_eq!(ack["output"], "Plan updated");
        assert!(batch[0].mcp_started().is_err());
        let call = &batch[1];
        let meta = call.metadata();
        assert_eq!(
            dispatch_id(&&meta, "t", "u").unwrap().as_deref(),
            Some("wire")
        );
        assert!(dispatch_id(&&meta, "t", "other").unwrap().is_none());
        assert_eq!(meta["itemId"], "provider");
        assert_eq!(call.arguments, response["output"][2]["arguments"]);
        let started = call.mcp_started().unwrap();
        assert!(crate::wire::item(&started["item"]));
        assert_eq!(started["item"]["id"], "wire");
        assert_eq!(started["item"]["arguments"]["amount"], 9007199254740993u64);
        assert_eq!(started["item"]["arguments"]["call_id"], "business");
        let (finished, reply) = call
            .mcp_completed(
                &json!({"content":[],"structuredContent":{"ok":true},"_meta":{"private":1}}),
                100,
            )
            .unwrap();
        assert!(crate::wire::item(&finished["item"]));
        assert_eq!(finished["item"]["id"], started["item"]["id"]);
        assert_eq!(
            reply["output"],
            "Wall time: 0.1000 seconds\nOutput:\n{\"ok\":true}"
        );
        let (denied, feedback) = batch[2]
            .mcp_completed(
                &json!({"content":[{"type":"text","text":"denied"}],"isError":true}),
                1,
            )
            .unwrap();
        assert_eq!(denied["item"]["status"], "failed");
        assert_eq!(feedback["output"][1]["text"], "denied");
        let key = |parts: &[&str]| Ok(parts.join("#"));
        let pending = ToolBatch::settled(&&response, key).unwrap();
        response["output"]
            .as_array_mut()
            .unwrap()
            .extend([ack, reply]);
        assert!(!pending.ready(&&response["output"], key).unwrap());
        response["output"].as_array_mut().unwrap().push(feedback);
        assert!(pending.ready(&&response["output"], key).unwrap());
    }

    #[test]
    fn malformed_progress_does_not_emit_a_plan() {
        let mut response = terminal();
        response["output"][1]["arguments"] =
            json!(r#"{"plan":[{"step":"do","status":"inProgress"}]}"#);
        let (event, feedback) = calls(&response).unwrap()[0].plan_update().unwrap();
        assert!(event.is_none());
        assert!(feedback["output"]
            .as_str()
            .unwrap()
            .starts_with("failed to parse function arguments:"));
        assert_eq!(feedback["call_id"], "p");
    }
}
