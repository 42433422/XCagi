//! Codex 0.171.0 app-server-protocol v1 and v2/{thread,thread_data,turn,item}.
//! Check wire shapes here. The host owns the scoped identity and pinned policy.
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{IntoPyDict, PyDict, PyList},
};
use serde_json::{json, Value};

pub(crate) fn denial(method: &str) -> Value {
    match method {
        "item/commandExecution/requestApproval" | "item/fileChange/requestApproval" => {
            json!({"decision":"decline"})
        }
        "item/permissions/requestApproval" => json!({"permissions":{}, "scope":"turn"}),
        "mcpServer/elicitation/request" => json!({"action":"decline", "content":null}),
        _ => json!({}),
    }
}

fn list(v: &Value, check: impl Fn(&Value) -> bool) -> bool {
    v.as_array().is_some_and(|a| a.iter().all(check))
}

fn strings(row: &Value, fields: &[&str]) -> bool {
    fields.iter().all(|key| row[*key].is_string())
}

fn optional_strings(row: &Value, fields: &[&str]) -> bool {
    fields
        .iter()
        .all(|key| row[*key].is_null() || row[*key].is_string())
}

fn one_of(value: &Value, names: &[&str]) -> bool {
    value.as_str().is_some_and(|name| names.contains(&name))
}

pub(crate) fn item(row: &Value) -> bool {
    if !row["id"].is_string() {
        return false;
    }
    let status = &row["status"];
    let tool_status = one_of(status, &["inProgress", "completed", "failed"]);
    let phase = &row["phase"];
    match row["type"].as_str().unwrap_or_default() {
        "agentMessage" => {
            row["text"].is_string()
                && (phase.is_null()
                    || one_of(phase, &["commentary", "partial_answer", "final_answer"]))
        }
        "plan" => row["text"].is_string(),
        "mcpToolCall" | "dynamicToolCall" => {
            tool_status
                && row["tool"].is_string()
                && row.get("arguments").is_some()
                && (row["type"] != "mcpToolCall" || row["server"].is_string())
        }
        "commandExecution" => {
            (tool_status || status == "declined")
                && strings(row, &["command", "cwd"])
                && row["commandActions"].is_array()
        }
        "fileChange" => (tool_status || status == "declined") && row["changes"].is_array(),
        "collabAgentToolCall" => {
            (tool_status || status == "interrupted")
                && strings(row, &["tool", "senderThreadId"])
                && row["agentsStates"].is_object()
                && list(&row["receiverThreadIds"], Value::is_string)
        }
        "subAgentActivity" => strings(row, &["agentThreadId", "agentPath", "kind"]),
        "userMessage" => row["content"].is_array(),
        "hookPrompt" => row["fragments"].is_array(),
        "functionCallOutput" => {
            row["name"].is_string() && (row["output"].is_string() || row["output"].is_array())
        }
        "enteredReviewMode" | "exitedReviewMode" => row["review"].is_string(),
        "webSearch" => row["query"].is_string(),
        "imageView" => row["path"].is_string(),
        "sleep" => row["durationMs"].is_i64(),
        "imageGeneration" => {
            status.is_string() && (row["fileId"].is_string() || row["result"].is_string())
        }
        "reasoning" | "contextCompaction" => true,
        _ => false,
    }
}

pub(crate) fn turn(row: &Value) -> bool {
    row["id"].is_string()
        && (row["status"] == "inProgress" || one_of(&row["status"], &crate::TURN_ENDS))
        && (row["itemsView"].is_null()
            || one_of(&row["itemsView"], &["full", "summary", "notLoaded"]))
        && (row["error"].is_null() || row["error"]["message"].is_string())
        && list(&row["items"], item)
}

fn thread(row: &Value) -> bool {
    let status = &row["status"];
    let source = &row["source"];
    strings(row, &["id", "sessionId", "preview"])
        && strings(row, &["cliVersion", "cwd", "modelProvider"])
        && row["createdAt"].is_i64()
        && row["updatedAt"].is_i64()
        && row["ephemeral"].is_boolean()
        && (one_of(source, &["cli", "vscode", "exec", "appServer", "unknown"])
            || source["custom"].is_string()
            || source["subAgent"].is_string()
            || source["subAgent"].is_object())
        && (one_of(&status["type"], &["notLoaded", "idle", "systemError"])
            || status["type"] == "active"
                && list(&status["activeFlags"], |flag| {
                    one_of(flag, &["waitingOnApproval", "waitingOnUserInput"])
                }))
        && list(&row["turns"], turn)
}

pub(crate) fn validate(method: &str, result: &Value) -> bool {
    if !result.is_object() {
        return false;
    }
    match method {
        "initialize" => {
            let info = &result["serverInfo"];
            (result["userAgent"].is_string() || info["version"].is_string())
                && (info.is_null()
                    || info.is_object() && optional_strings(info, &["name", "version"]))
                && optional_strings(result, &["userAgent", "platformOs", "platformFamily"])
        }
        "thread/start" | "thread/resume" => {
            let reviewers = ["user", "auto_review", "guardian_subagent"];
            strings(result, &["cwd", "model", "modelProvider"])
                && one_of(&result["approvalsReviewer"], &reviewers)
                && (result["approvalPolicy"].is_string()
                    || result["approvalPolicy"]["granular"].is_object())
                && result["sandbox"]["type"].is_string()
                && (result["instructionSources"].is_null()
                    || list(&result["instructionSources"], Value::is_string))
                && thread(&result["thread"])
        }
        "thread/read" => thread(&result["thread"]),
        "turn/start" => turn(&result["turn"]),
        "thread/inject_items" | "thread/compact/start" | "turn/interrupt" => true,
        _ => false,
    }
}

#[pyfunction]
fn wire_history<'py>(thread_id: &str, history: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyDict>> {
    let py = history.py();
    let items = PyList::empty(py);
    for record in history.try_iter()? {
        let record = record?;
        let role = record.get_item("role")?;
        role.hash()?;
        let kind = match role.extract::<&str>() {
            Ok("user") => "input_text",
            Ok("assistant") => "output_text",
            _ => continue,
        };
        let part = [("type", kind)].into_py_dict(py)?;
        part.set_item("text", record.get_item("content")?)?;
        let message = [("type", "message")].into_py_dict(py)?;
        message.set_item("role", role)?;
        message.set_item("content", [part])?;
        items.append(message)?;
    }
    let params = [("items", items)].into_py_dict(py)?;
    params.set_item("threadId", thread_id)?;
    Ok(params)
}

#[pyfunction(signature=(thread_id, text=None, feedback=None, schema=None))]
fn wire_turn<'py>(
    py: Python<'py>,
    thread_id: &str,
    text: Option<&str>,
    feedback: Option<&str>,
    schema: Option<&Bound<'py, PyDict>>,
) -> PyResult<Bound<'py, PyDict>> {
    let params = [("threadId", thread_id)].into_py_dict(py)?;
    let input = PyList::empty(py);
    match (text, feedback) {
        (Some(text), None) => input.append([("type", "text"), ("text", text)].into_py_dict(py)?)?,
        (None, Some(reply)) => {
            let output = [("name", "verify_runtime_goal"), ("output", reply)].into_py_dict(py)?;
            output.set_item("retain", false)?;
            params.set_item("toolOutput", output)?;
        }
        _ => {
            return Err(PyValueError::new_err(
                "Supply either user text or host goal feedback",
            ))
        }
    }
    params.set_item("input", input)?;
    if let Some(schema) = schema.filter(|d| !d.is_empty()) {
        params.set_item("outputSchema", schema)?;
    }
    Ok(params)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("CODEX_PROTOCOL_VERSION", "0.171.0")?;
    m.add_function(wrap_pyfunction!(wire_history, m)?)?;
    m.add_function(wrap_pyfunction!(wire_turn, m)?)
}
