//! Codex 0.171.0 app-server-protocol v1 and v2/{thread,thread_data,turn,item}.
//! Check wire shapes here. The host owns the scoped identity and pinned policy.
#[cfg(feature = "python")]
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};
use serde_json::{json, Value};

mod history;
pub use history::History;

// Codex 0.171.0 core-plugins/remote/share/local_paths + rollout/recorder.
// A new binding must win the filesystem claim before it can own any turns.
#[cfg(feature = "python")]
#[pyfunction(signature = (path, text, *, create_only=false))]
fn write_private(path: std::path::PathBuf, text: &str, create_only: bool) -> std::io::Result<()> {
    use std::io::{ErrorKind, Write};
    let parent = path.parent().ok_or(ErrorKind::InvalidInput)?;
    let mut tmp = tempfile::NamedTempFile::new_in(parent)?;
    tmp.write_all(text.as_bytes())?;
    // Match os.fsync on Unix. sync_all requests a full device flush on macOS.
    #[cfg(unix)]
    rustix::fs::fsync(tmp.as_file())?;
    #[cfg(not(unix))]
    tmp.as_file().sync_all()?;
    if create_only {
        tmp.persist_noclobber(&path)
    } else {
        tmp.persist(&path)
    }
    .map_err(|err| err.error)?;
    #[cfg(unix)]
    rustix::fs::fsync(std::fs::File::open(parent)?)?;
    Ok(())
}

// Codex tools/orchestrator checks the effective workspace profile for each
// attempt. A resumed XCAGI turn must also retain exactly its original grant.
#[cfg(feature = "python")]
#[pyfunction]
fn wire_workspace(
    context: &Bound<'_, PyDict>,
    platform: &str,
    eligible: bool,
    market_admin: &Bound<'_, PyAny>,
    previous: Option<bool>,
) -> PyResult<Option<bool>> {
    use crate::context::View;
    let authorized = || -> PyResult<bool> {
        if !eligible || !matches!(platform, "darwin" | "linux") {
            return Ok(false);
        }
        for key in ["employee_id", "parent_run_id", "mod_id", "active_mod_id"] {
            if context.as_any().field(key)?.is_truthy()? {
                return Ok(false);
            }
        }
        for key in [
            "_credential_authorization",
            "_mod_authorization",
            "_employee_gate_contract",
        ] {
            if context.contains(key)? {
                return Ok(false);
            }
        }
        let actor = context.as_any().get_item("_actor_authorization")?;
        if market_admin.call1((context,))?.is_truthy()? {
            return Ok(true);
        }
        let role = actor.get_item("role")?;
        let tier = actor.get_item("tier")?;
        if !role.eq(&tier)?
            || !tier.eq("admin")?
            || actor.get_item("tenant_id")?.is_truthy()?
            || actor.get_item("execution_tenant_id")?.is_truthy()?
        {
            return Ok(false);
        }
        let market = actor.get_item("market_authorization")?;
        Ok(market.get_item("account_owner_id")?.is_none()
            && market.get_item("session_owner_id")?.is_none()
            && market.get_item("impersonating_owner_id")?.is_none())
    };
    let live = authorized()?;
    Ok((live || previous != Some(true)).then_some(previous.unwrap_or(live)))
}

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

/// XCAGI never inherits the parent application's provider, sandbox or approval policy.
pub struct ThreadPolicy<'a> {
    pub cwd: &'a str,
    pub model: &'a str,
    pub workspace: bool,
}

impl ThreadPolicy<'_> {
    pub fn request(
        &self,
        instructions: Option<&str>,
        resume: Option<&str>,
    ) -> (&'static str, Value) {
        let mut p = json!({"cwd": self.cwd, "model": self.model, "modelProvider": PROVIDER, "approvalPolicy": APPROVAL});
        if self.workspace {
            p["permissions"] = WORKSPACE.into();
        } else {
            p["sandbox"] = "read-only".into();
        }
        if let Some(text) = instructions {
            p["developerInstructions"] = text.into();
        }
        if let Some(id) = resume {
            p["threadId"] = id.into();
            p["excludeTurns"] = true.into();
            ("thread/resume", p)
        } else {
            ("thread/start", p)
        }
    }

    pub fn thread_id<'r>(&self, reply: &'r Value) -> Option<&'r str> {
        let policy = &reply["sandbox"];
        let profile = &reply["activePermissionProfile"];
        if reply["modelProvider"] != PROVIDER
            || reply["model"] != self.model
            || reply["cwd"] != self.cwd
            || reply["approvalPolicy"] != APPROVAL
            || !(reply["instructionSources"].is_null()
                || reply["instructionSources"]
                    .as_array()
                    .is_some_and(Vec::is_empty))
        {
            return None;
        }
        if self.workspace {
            if policy["type"] != "workspaceWrite"
                || profile["id"] != WORKSPACE
                || !profile["extends"].is_null()
                || policy["networkAccess"] != false
                || policy["excludeTmpdirEnvVar"] != true
                || policy["excludeSlashTmp"] != true
                || !policy["writableRoots"]
                    .as_array()
                    .is_some_and(Vec::is_empty)
            {
                return None;
            }
        } else if policy["type"] != "readOnly" {
            return None;
        }
        reply["thread"]["id"].as_str()
    }
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn thread_binding<'a>(
    scope: &'a str,
    thread: &'a str,
    model: &'a str,
    workspace: bool,
) -> std::collections::BTreeMap<&'static str, &'a str> {
    let mut fields = std::collections::BTreeMap::from([
        ("scope", scope),
        ("thread_id", thread),
        ("model", model),
        ("provider", PROVIDER),
        ("runtime_version", PROTOCOL),
    ]);
    if workspace {
        fields.insert("permissions", WORKSPACE);
    }
    fields
}

/// Only caller text and published assistant text can cross a thread boundary.
#[derive(serde::Serialize)]
#[cfg_attr(feature = "python", derive(IntoPyObject))]
pub struct HistoryMessage<T> {
    #[serde(rename = "type")]
    #[cfg_attr(feature = "python", pyo3(item("type")))]
    kind: &'static str,
    role: &'static str,
    content: [TextPart<T>; 1],
}
#[derive(serde::Serialize)]
#[cfg_attr(feature = "python", derive(IntoPyObject))]
struct TextPart<T> {
    #[serde(rename = "type")]
    #[cfg_attr(feature = "python", pyo3(item("type")))]
    kind: &'static str,
    text: T,
}

pub fn history_message<T, E>(
    role: &str,
    text: impl FnOnce() -> Result<T, E>,
) -> Result<Option<HistoryMessage<T>>, E> {
    let (role, kind) = match role {
        "user" => ("user", "input_text"),
        "assistant" => ("assistant", "output_text"),
        _ => return Ok(None),
    };
    Ok(Some(HistoryMessage {
        kind: "message",
        role,
        content: [TextPart {
            kind,
            text: text()?,
        }],
    }))
}

pub fn turn_params(
    thread_id: &str,
    text: Option<&str>,
    feedback: Option<&str>,
) -> Result<Value, &'static str> {
    match (text, feedback) {
        (Some(text), None) => {
            Ok(json!({"threadId":thread_id,"input":[{"type":"text","text":text}]}))
        }
        (None, Some(output)) => Ok(
            json!({"threadId":thread_id,"toolOutput":{"name":"verify_runtime_goal","output":output,"retain":false},"input":[]}),
        ),
        _ => Err("Supply either user text or host goal feedback"),
    }
}

#[cfg(feature = "python")]
fn dictionary<'py>(py: Python<'py>, value: Value) -> PyResult<Bound<'py, PyDict>> {
    Ok(py
        .import("json")?
        .call_method1("loads", (value.to_string(),))?
        .cast_into()?)
}

#[cfg(feature = "python")]
#[pyfunction]
fn wire_history<'py>(thread_id: &str, history: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyDict>> {
    let items = pyo3::types::PyList::empty(history.py());
    for record in history.try_iter()? {
        let record = record?;
        let role = record.get_item("role")?;
        role.hash()?;
        if let Some(message) = history_message(role.extract::<&str>().unwrap_or(""), || {
            record.get_item("content")
        })? {
            items.append(message)?;
        }
    }
    let params = PyDict::new(history.py());
    params.set_item("items", items)?;
    params.set_item("threadId", thread_id)?;
    Ok(params)
}

#[cfg(feature = "python")]
#[pyfunction(signature=(thread_id,text=None,feedback=None,schema=None))]
fn wire_turn<'py>(
    py: Python<'py>,
    thread_id: &str,
    text: Option<&str>,
    feedback: Option<&str>,
    schema: Option<&Bound<'py, PyDict>>,
) -> PyResult<Bound<'py, PyDict>> {
    let params = dictionary(
        py,
        turn_params(thread_id, text, feedback).map_err(PyValueError::new_err)?,
    )?;
    if let Some(schema) = schema.filter(|d| !d.is_empty()) {
        params.set_item("outputSchema", schema)?;
    }
    Ok(params)
}

#[cfg(feature = "python")]
#[pyfunction]
fn wire_thread<'py>(
    py: Python<'py>,
    cwd: &str,
    model: &str,
    instructions: Option<&str>,
    resume: Option<&str>,
    workspace: bool,
) -> PyResult<(&'static str, Bound<'py, PyDict>)> {
    let (method, params) = ThreadPolicy {
        cwd,
        model,
        workspace,
    }
    .request(instructions, resume);
    Ok((method, dictionary(py, params)?))
}

#[cfg(feature = "python")]
#[pyfunction]
fn wire_thread_id(
    cwd: &str,
    model: &str,
    reply: &Bound<'_, PyDict>,
    workspace: bool,
) -> PyResult<Option<String>> {
    let data = reply
        .py()
        .import("json")?
        .call_method1("dumps", (reply,))?
        .extract::<String>()?;
    let value: Value =
        serde_json::from_str(&data).map_err(|_| PyValueError::new_err("Invalid thread reply"))?;
    Ok(ThreadPolicy {
        cwd,
        model,
        workspace,
    }
    .thread_id(&value)
    .map(str::to_owned))
}

const PROVIDER: &str = "xcmax_gateway";
pub const PROTOCOL: &str = "0.171.0";
pub const NATIVE: &str = "xcagi-responses-v1";
pub const LEGACY: &str = "codex-app-server";

// Codex thread_manager resumes from stored history, not a fresh launch
// preference. Only an already frozen CLI grant can require the old rollout.
// A queued task that has never acquired a runtime starts in XCAGI.
pub fn transport<V: crate::context::View>(metadata: V) -> Result<Option<&'static str>, V::Error> {
    let label = metadata.get("runtime_transport")?;
    let explicit = match label.as_ref() {
        None => None,
        Some(v) => match v.string() {
            Some(NATIVE) => Some(NATIVE),
            Some(LEGACY) => Some(LEGACY),
            _ => return Ok(None),
        },
    };
    let state = metadata.field("xiaox_runtime")?;
    let config = state.field("runtime_config")?;
    if !state.is_object() || (!config.is_null() && !config.is_object()) {
        return Ok(None);
    }
    let version = config.get("runtime_version")?;
    let sdk = config.field("sdk_version")?;
    let thread = state.field("thread_id")?;
    let bound = match version.as_ref().and_then(V::string) {
        Some(PROTOCOL) if sdk.string() == Some(PROTOCOL) => LEGACY,
        Some(NATIVE) if sdk.is_null() => NATIVE,
        None if version.is_none() && sdk.is_null() => {
            if explicit == Some(NATIVE) {
                return Ok(Some(NATIVE));
            }
            let fresh =
                !config.truthy()? && !thread.truthy()? && !state.field("generation")?.truthy()?;
            return Ok(fresh.then_some(NATIVE));
        }
        _ => return Ok(None),
    };
    if explicit.is_some_and(|name| name != bound)
        || (bound == LEGACY && thread.string().is_some_and(|id| id.starts_with("xcagi-")))
    {
        return Ok(None);
    }
    Ok(Some(bound))
}

#[cfg(feature = "python")]
#[pyfunction]
fn wire_transport(metadata: &Bound<'_, PyDict>) -> PyResult<Option<&'static str>> {
    transport(metadata.as_any().clone())
}

#[test]
fn only_a_matching_frozen_cli_grant_can_resume_a_cli_rollout() {
    let mut meta = json!({"runtime_transport":LEGACY,"xiaox_runtime":{"generation":0}});
    assert_eq!(transport(&meta).unwrap(), Some(NATIVE));
    meta["xiaox_runtime"]["thread_id"] = json!("old");
    assert_eq!(transport(&meta).unwrap(), None);
    meta["xiaox_runtime"]["runtime_config"] =
        json!({"runtime_version":PROTOCOL,"sdk_version":PROTOCOL});
    assert_eq!(transport(&meta).unwrap(), Some(LEGACY));
    meta.as_object_mut().unwrap().remove("runtime_transport");
    assert_eq!(transport(&meta).unwrap(), Some(LEGACY));
    for name in [json!(NATIVE), json!("unknown"), Value::Null] {
        meta["runtime_transport"] = name;
        assert_eq!(transport(&meta).unwrap(), None);
    }
}

const APPROVAL: &str = "never";
pub const WORKSPACE: &str = "xcagi-task";
const ISOLATED: &str = r#"default_permissions = "xcagi-task"
allow_login_shell = false
shell_environment_policy.inherit = "core"
permissions.xcagi-task.filesystem.":minimal" = "read"
permissions.xcagi-task.filesystem.":workspace_roots" = "write"
permissions.xcagi-task.network.enabled = false"#;

// Linux's inner bubblewrap stage re-executes current_exe(). Under :minimal
// the packaged executable is outside the visible filesystem. Bind that exact
// file read-only, never its environment, directory, a glob or a workspace path.
fn quote(s: &str) -> String {
    Value::from(s).to_string().replace('\x7f', "\\u007f")
}

pub fn linux_reexec(binary: &str) -> Result<String, &'static str> {
    let path = std::path::Path::new(binary);
    if !path.is_absolute() || !path.is_file() || binary.contains(['*', '?', '[', ']']) {
        return Err("Linux workspace requires an exact runtime executable");
    }
    Ok(format!(
        "permissions.{WORKSPACE}.filesystem.{} = \"read\"\n",
        quote(binary)
    ))
}

#[cfg(feature = "python")]
#[pyfunction(name = "linux_reexec")]
fn py_linux_reexec(binary: &str) -> PyResult<String> {
    linux_reexec(binary).map_err(PyValueError::new_err)
}

/// Codex ModelProviderInfo and McpServerConfig. Credentials stay in launcher
/// environment variables. Tool approval only admits the request to the host.
fn validate_catalog(window: u64, limit: Option<u64>, tools: &[String]) -> Result<(), &'static str> {
    if window == 0 {
        return Err("Xiaox context capacity must be supplied by the model route");
    }
    if limit.is_some_and(|limit| limit == 0 || limit >= window) {
        return Err("Xiaox compaction threshold must fit the model context");
    }
    let mut seen = std::collections::HashSet::new();
    if tools.is_empty()
        || tools
            .iter()
            .any(|name| crate::mcp::BRIDGE.get(name).is_none() || !seen.insert(name))
    {
        return Err("Xiaox may only expose the controlled business bridge tools");
    }
    Ok(())
}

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
    validate_catalog(window, limit, &tools)?;
    // JSON strings are TOML basic strings except for the unescaped DEL byte.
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

#[test]
fn native_config_validates_context_and_bridge_before_launch() {
    let policy =
        |window, limit, tools| wire_config("model", window, limit, "provider", "mcp", tools, false);
    for (window, limit) in [(0, None), (128, Some(0)), (128, Some(128))] {
        assert!(policy(window, limit, vec!["execute_read".into()]).is_err());
    }
    assert!(policy(128, None, vec!["execute_read".into(); 2]).is_err());
    assert!(policy(128, None, vec!["execute_read".into()]).is_ok());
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
    workspace: Option<bool>,
) -> PyResult<String> {
    // Ordinary native turns use the same admission checks but need no CLI configuration.
    let Some(workspace) = workspace else {
        validate_catalog(window, limit, &tools).map_err(PyValueError::new_err)?;
        return Ok(String::new());
    };
    wire_config(model, window, limit, provider, mcp, tools, workspace)
        .map_err(PyValueError::new_err)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("XIAOX_PROVIDER", PROVIDER)?;
    native_functions!(m;
        wire_workspace, py_wire_config, py_linux_reexec, thread_binding, wire_thread,
        wire_thread_id, write_private,
    )?;
    m.add("CODEX_PROTOCOL_VERSION", PROTOCOL)?;
    m.add("NATIVE_TRANSPORT", NATIVE)?;
    m.add("CLI_TRANSPORT", LEGACY)?;
    native_functions!(m; wire_history, wire_turn, wire_transport)
}
