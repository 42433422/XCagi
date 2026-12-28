//! Codex 0.171.0 app-server-protocol v1 and v2/{thread,thread_data,turn,item}.
//! Check wire shapes here. The host owns the scoped identity and pinned policy.
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{IntoPyDict, PyDict, PyList, PyString},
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

pub fn validate(method: &str, result: &Value) -> bool {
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

#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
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

const PROVIDER: &str = "xcmax_gateway";
pub const PROTOCOL: &str = "0.171.0";
const APPROVAL: &str = "never";
pub const WORKSPACE: &str = "xcagi-task";
const ISOLATED: &str = r#"default_permissions = "xcagi-task"
allow_login_shell = false
shell_environment_policy.inherit = "core"
permissions.xcagi-task.filesystem.":minimal" = "read"
permissions.xcagi-task.filesystem.":workspace_roots" = "write"
permissions.xcagi-task.network.enabled = false"#;

/// Codex ModelProviderInfo and McpServerConfig. Credentials stay in launcher
/// environment variables. Tool approval only admits the request to the host.
pub fn wire_config(
    model: &str,
    window: u64,
    limit: Option<u64>,
    provider: &str,
    mcp: &str,
    tools: Vec<String>,
    workspace: bool,
) -> Result<String, &'static str> {
    use std::fmt::Write;
    let mut seen = std::collections::HashSet::new();
    if tools.is_empty()
        || tools
            .iter()
            .any(|name| crate::mcp::BRIDGE.get(name).is_none() || !seen.insert(name))
    {
        return Err("Invalid bridge tool list");
    }
    // JSON strings are TOML basic strings except for the unescaped DEL byte.
    let quote = |s: &str| Value::from(s).to_string().replace('\x7f', "\\u007f");
    let sandbox = if workspace {
        ISOLATED
    } else {
        r#"sandbox_mode = "read-only""#
    };
    let mut config = format!(
        r#"model = {}
model_provider = "{PROVIDER}"
model_context_window = {window}
tool_output_token_limit = 4096
approval_policy = "{APPROVAL}"
{sandbox}
features.shell_tool = {workspace}
features.unified_exec = {workspace}
project_doc_max_bytes = 0
web_search = "disabled"
check_for_update_on_startup = false
cli_auth_credentials_store = "file"
mcp_oauth_credentials_store = "file"
analytics.enabled = false
feedback.enabled = false
otel.exporter = "none"
agents.enabled = false
tools.experimental_request_user_input.enabled = false
tools.update_plan.enabled = true
features.skip_host_skill_discovery = true
plugins._default.enabled = false
skills.include_instructions = false
skills.bundled.enabled = false
memories.generate_memories = false
memories.use_memories = false
"#,
        quote(model)
    );
    for name in "api_key_model_discovery api_key_cyber_access_programs shell_snapshot \
        apply_patch_freeform default_mode_request_user_input goals view_image browser_use \
        computer_use image_generation code_mode apps plugins remote_plugin hooks memories memory_tool \
        multi_agent_v2 request_permissions_tool skill_search skill_mcp_dependency_install \
        search_tool tool_search".split_ascii_whitespace() {
        writeln!(config, "features.{name} = false").unwrap();
    }
    if let Some(n) = limit {
        writeln!(config, "model_auto_compact_token_limit = {n}").unwrap();
    }
    write!(
        config,
        r#"[model_providers.{PROVIDER}]
name = "XCMAX scoped gateway"
base_url = {}
env_key = "XCMAX_XIAOX_PROVIDER_KEY"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
capabilities.remote_compaction = "unsupported"
capabilities.external_web_access = false
[mcp_servers.xcmax]
url = {}
bearer_token_env_var = "XCMAX_XIAOX_MCP_TOKEN"
required = true
enabled_tools = {}
supports_parallel_tool_calls = true
default_tools_approval_mode = "prompt"
"#,
        quote(provider),
        quote(mcp),
        json!(tools)
    )
    .unwrap();
    for name in tools {
        writeln!(
            config,
            "[mcp_servers.xcmax.tools.{}]\napproval_mode = \"approve\"",
            quote(&name)
        )
        .unwrap();
    }
    Ok(config)
}

#[cfg(feature = "python")]
#[pyfunction(name = "wire_config")]
fn py_wire_config(
    model: &str,
    window: u64,
    limit: Option<u64>,
    provider: &str,
    mcp: &str,
    tools: Vec<String>,
    workspace: bool,
) -> PyResult<String> {
    wire_config(model, window, limit, provider, mcp, tools, workspace)
        .map_err(PyValueError::new_err)
}

#[cfg(feature = "python")]
#[pyfunction]
fn thread_binding<'py>(
    py: Python<'py>,
    scope: &str,
    thread: &str,
    model: &str,
    workspace: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let row = [
        ("scope", scope),
        ("thread_id", thread),
        ("model", model),
        ("provider", PROVIDER),
        ("runtime_version", PROTOCOL),
    ]
    .into_py_dict(py)?;
    if workspace {
        row.set_item("permissions", WORKSPACE)?;
    }
    Ok(row)
}

#[cfg(feature = "python")]
#[pyfunction]
fn wire_thread<'py>(
    py: Python<'py>,
    cwd: &Bound<'py, PyString>,
    model: &Bound<'py, PyString>,
    instructions: Option<&Bound<'py, PyString>>,
    resume: Option<&Bound<'py, PyString>>,
    workspace: bool,
) -> PyResult<(&'static str, Bound<'py, PyDict>)> {
    let params = [
        (intern!(py, "cwd"), cwd),
        (intern!(py, "model"), model),
        (intern!(py, "modelProvider"), intern!(py, PROVIDER)),
        (intern!(py, "approvalPolicy"), intern!(py, APPROVAL)),
        if workspace {
            (intern!(py, "permissions"), intern!(py, "xcagi-task"))
        } else {
            (intern!(py, "sandbox"), intern!(py, "read-only"))
        },
    ]
    .into_py_dict(py)?;
    if let Some(value) = instructions {
        params.set_item(intern!(py, "developerInstructions"), value)?;
    }
    if let Some(id) = resume {
        params.set_item(intern!(py, "threadId"), id)?;
        params.set_item(intern!(py, "excludeTurns"), true)?;
        Ok(("thread/resume", params))
    } else {
        Ok(("thread/start", params))
    }
}

#[cfg(feature = "python")]
#[pyfunction]
fn wire_thread_id<'py>(
    cwd: &Bound<'py, PyString>,
    model: &Bound<'py, PyString>,
    reply: &Bound<'py, PyDict>,
    workspace: bool,
) -> PyResult<Option<Bound<'py, PyString>>> {
    let py = reply.py();
    if !dict_field!(reply, "modelProvider").eq(intern!(py, PROVIDER))?
        || !dict_field!(reply, "model").eq(model)?
        || !dict_field!(reply, "cwd").eq(cwd)?
        || !dict_field!(reply, "approvalPolicy").eq(intern!(py, APPROVAL))?
        || dict_field!(reply, "instructionSources").is_truthy()?
    {
        return Ok(None);
    }
    let sandbox = dict_field!(reply, "sandbox");
    let thread = dict_field!(reply, "thread");
    if let (Ok(policy), Ok(row)) = (sandbox.cast::<PyDict>(), thread.cast::<PyDict>()) {
        let kind = dict_field!(policy, "type");
        if workspace {
            let active = dict_field!(reply, "activePermissionProfile");
            let Ok(profile) = active.cast::<PyDict>() else {
                return Ok(None);
            };
            if !kind.eq("workspaceWrite")?
                || !dict_field!(profile, "id").eq(WORKSPACE)?
                || !dict_field!(profile, "extends").is_none()
                || !dict_field!(policy, "networkAccess").is(false.into_pyobject(py)?)
                || !dict_field!(policy, "excludeTmpdirEnvVar").is(true.into_pyobject(py)?)
                || !dict_field!(policy, "excludeSlashTmp").is(true.into_pyobject(py)?)
                || !dict_field!(policy, "writableRoots").eq(PyList::empty(py))?
            {
                return Ok(None);
            }
        } else if !kind.eq(intern!(py, "readOnly"))? {
            return Ok(None);
        }
        return Ok(dict_field!(row, "id").cast_into::<PyString>().ok());
    }
    Ok(None)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("XIAOX_PROVIDER", PROVIDER)?;
    m.add_function(wrap_pyfunction!(py_wire_config, m)?)?;
    m.add_function(wrap_pyfunction!(thread_binding, m)?)?;
    m.add_function(wrap_pyfunction!(wire_thread, m)?)?;
    m.add_function(wrap_pyfunction!(wire_thread_id, m)?)?;
    m.add("CODEX_PROTOCOL_VERSION", PROTOCOL)?;
    m.add_function(wrap_pyfunction!(wire_history, m)?)?;
    m.add_function(wrap_pyfunction!(wire_turn, m)?)
}
