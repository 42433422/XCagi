//! Codex core/src/tools/router.rs::exposes_tool, restricted to XCAGI's
//! bound MCP functions and native progress. Never normalize a provider's call id.
mod calls;
#[cfg(feature = "python")]
mod views;
pub use calls::{plan_tool, ModelCall, ToolKind};

#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyBytes, PyDict, PyInt, PyList, PySet, PyString, PyType},
};
use serde_json::{value::RawValue, Value};
use std::collections::{HashMap, HashSet};

/// Model proposals and live dispatch share the same authority boundary.
/// The three business targets select an existing object, never the host run.
#[cfg_attr(feature = "python", pyfunction)]
pub fn model_authority_override(keys: Vec<String>, tool: &str, action: &str) -> bool {
    use crate::arguments::{CONTROL, IDENTITY};
    let business = matches!(
        (tool, action),
        ("elt_import", "preview" | "execute") | ("enterprise_cognition", "evaluate")
    );
    #[rustfmt::skip]
    const DISPATCH: &[&str] = &[
        "human_approved", "approved_by", "approved_step_id", "approval_id", "approval_grant",
        "approval_request_id", "approval_receipt", "runtime_context", "tool_schema_digest",
        "idempotency_key", "business_action_id", "call_id", "tool_call_id", "step_id", "node_id",
        "task_id", "parent_run_id",
    ];
    keys.iter().map(String::as_str).any(|key| {
        key.starts_with('_')
            || CONTROL.contains(&key)
            || DISPATCH.contains(&key)
            || (key == "run_id" && !business)
            || (key != "authenticated_local_user_id" && IDENTITY.contains(&key))
    })
}

#[derive(Debug)]
pub enum ToolError {
    Request(u16, &'static str),
    Item(&'static str),
    Function(Option<String>, String),
    Response,
    Identity,
    Arguments,
    Conflict,
    #[cfg(feature = "python")]
    Host(PyErr),
}
use ToolError::*;
type Result<T> = std::result::Result<T, ToolError>;

// Borrow the provider objects. In particular, converting Python objects to
// JSON first would erase their original identity and strict input types.
pub trait CallIds: crate::context::View {
    type Set;
    fn set(&self) -> std::result::Result<Self::Set, Self::Error>;
    fn seen(&self, set: &mut Self::Set, add: bool) -> std::result::Result<bool, Self::Error>;
}
trait Node: CallIds<Error: Into<ToolError>> {
    type Digest;
    fn required(&self, k: &'static str) -> Result<Self> {
        self.get(k).map_err(Into::into)?.ok_or(Conflict)
    }
    fn text(&self) -> &str {
        self.string().unwrap_or(UNKNOWN)
    }
    fn lookup(&self, key: &'static str) -> Result<Option<Self>> {
        if !self.is_object() {
            return Err(Conflict);
        }
        self.get(key).map_err(Into::into)
    }
    fn value(&self, k: &'static str) -> Result<Self> {
        Ok(self.lookup(k)?.unwrap_or_else(|| self.null()))
    }
    fn function_call(&self) -> Result<bool> {
        self.value("type")?
            .equals("function_call")
            .map_err(Into::into)
    }
    fn truth(&self) -> Result<bool> {
        self.truthy().map_err(Into::into)
    }
    fn equals_node(&self, other: &Self) -> Result<bool> {
        self.same(other).map_err(Into::into)
    }
    fn index(&self) -> (bool, Option<usize>);
    fn valid(&self, optional: bool) -> Result<bool>;
    fn equal_digest(a: &Self::Digest, b: &Self::Digest) -> Result<bool>;
}

impl From<std::convert::Infallible> for ToolError {
    fn from(e: std::convert::Infallible) -> Self {
        match e {}
    }
}

impl<'a> CallIds for &'a Value {
    type Set = HashSet<&'a Value>;
    fn set(&self) -> std::result::Result<Self::Set, Self::Error> {
        Ok(HashSet::new())
    }
    fn seen(&self, set: &mut Self::Set, add: bool) -> std::result::Result<bool, Self::Error> {
        Ok(if add {
            !set.insert(self)
        } else {
            set.contains(self)
        })
    }
}
impl Node for &Value {
    type Digest = Arg;
    fn index(&self) -> (bool, Option<usize>) {
        (
            self.is_i64() || self.is_u64(),
            self.as_u64().and_then(|v| v.try_into().ok()),
        )
    }
    fn valid(&self, optional: bool) -> Result<bool> {
        Ok(self.as_str().is_some_and(|s| {
            s.chars()
                .any(|c| !c.is_whitespace() && !('\x1c'..='\x1f').contains(&c))
                && (optional || s.chars().count() <= 256)
        }))
    }
    fn equal_digest(a: &Arg, b: &Arg) -> Result<bool> {
        Ok(a == b)
    }
}
const MCP: &str = "mcp__xcmax";
const UNKNOWN: &str = "unrecognized";

/// The wire accepts both a namespaced function and a flat MCP name.
pub fn mcp_name<'a>(namespace: &str, name: &'a str) -> Option<&'a str> {
    match namespace {
        MCP => Some(name),
        "" => name.strip_prefix("mcp__xcmax__"),
        _ => None,
    }
}

fn local(name: &str) -> bool {
    matches!(
        name,
        "list_mcp_resources"
            | "list_mcp_resource_templates"
            | "read_mcp_resource"
            | "request_user_input"
            | "view_image"
            | "get_goal"
            | "create_goal"
            | "update_goal"
    )
}

#[cfg_attr(feature = "python", pyclass(frozen, module = "xcagi_core"))]
pub struct ModelToolContract {
    bound: HashSet<String>,
    workspace: bool,
}

impl ModelToolContract {
    fn allowed(&self, ns: &str, name: &str) -> bool {
        (ns.is_empty()
            && (name == "update_plan"
                || self.workspace && matches!(name, "exec_command" | "write_stdin")))
            || mcp_name(ns, name).is_some_and(|n| self.bound.contains(n))
    }

    pub fn new(names: Vec<String>, workspace: bool) -> Self {
        Self {
            bound: names.into_iter().collect(),
            workspace,
        }
    }
    fn declarations<N: Node>(
        &self,
        tools: &N,
        mut keep: impl FnMut(N) -> Result<()>,
    ) -> Result<()> {
        for row in tools
            .list()
            .ok_or(Request(400, "Invalid model tool list"))?
        {
            if !row.is_object() {
                return Err(Request(400, "Invalid model tool"));
            }
            let name = row.lookup("name")?;
            if name.as_ref().is_some_and(|n| !n.is_string()) {
                return Err(Request(400, "Invalid model tool"));
            }
            let name = name.as_ref().map(Node::text).unwrap_or("");
            match row.value("type")?.text() {
                "function" if local(name) => continue,
                "function" if self.allowed("", name) => (),
                "namespace" if name == MCP => {
                    let children = row.value("tools")?;
                    let bad = || Request(400, "Invalid model tool namespace");
                    let mut allowed = true;
                    for child in children.list().ok_or_else(bad)? {
                        if !child.is_object() {
                            return Err(bad());
                        }
                        let n = child.value("name")?;
                        allowed &= child.value("type")?.text() == "function"
                            && n.is_string()
                            && self.allowed(MCP, n.text());
                    }
                    if !allowed {
                        return Err(Request(403, "Only bound MCP functions are allowed"));
                    }
                }
                _ => return Err(Request(403, "Only approved runtime tools are allowed")),
            }
            keep(row)?;
        }
        Ok(())
    }
    pub fn select_tools<'a>(&self, tools: &'a Value) -> Result<Vec<&'a Value>> {
        let mut selected = Vec::new();
        self.declarations(&tools, |row| {
            selected.push(row);
            Ok(())
        })?;
        Ok(selected)
    }
    fn check<N: Node>(&self, row: &N) -> Result<bool> {
        if !row.is_object() {
            return Err(Item("item_not_object"));
        }
        let kind = row.value("type")?;
        if !kind.is_string() {
            return Err(Item("item_type_not_string"));
        }
        match kind.text() {
            "message" | "reasoning" | "compaction" => return Ok(false),
            "function_call" => (),
            _ => return Err(Item("item_type_not_allowed")),
        }
        let raw = row.value("name")?;
        let name = raw.text();
        let namespace = row.value("namespace")?;
        let ns = (!namespace.is_null()).then(|| namespace.text());
        if raw.is_string() && self.allowed(ns.unwrap_or(""), name) {
            return Ok(true);
        }
        let public = ns.map(|n| if matches!(n, "" | MCP) { n } else { UNKNOWN }.to_owned());
        let name = if local(name) || self.allowed("", name) || self.allowed(MCP, name) {
            name
        } else {
            UNKNOWN
        };
        Err(Function(public, name.to_owned()))
    }
    pub fn validate_item(&self, item: &Value) -> Result<()> {
        self.check(&item).map(drop)
    }
    fn response<N: Node>(
        row: &N,
        check: impl Fn(&N) -> Result<bool>,
        mut args: impl FnMut(&N, &N) -> Result<()>,
    ) -> Result<()> {
        if !row.is_object() {
            return Err(Response);
        }
        let Some(output) = row.lookup("output")? else {
            return Ok(());
        };
        let entries = output.list().ok_or(Response)?;
        let complete = row.value("status")?.text() == "completed";
        let (mut calls, mut items) = (
            row.set().map_err(Into::into)?,
            row.set().map_err(Into::into)?,
        );
        for call in entries {
            if !check(&call)? || !complete {
                continue;
            }
            args(&call, &call.value("arguments")?)?;
            for (id, seen, optional) in [
                (call.value("call_id")?, &mut calls, false),
                (call.value("id")?, &mut items, true),
            ] {
                if optional && id.is_null() {
                    continue;
                }
                if !id.valid(optional)? || id.seen(seen, true).map_err(Into::into)? {
                    return Err(Identity);
                }
            }
        }
        Ok(())
    }
    pub fn validate_response(&self, response: &Value) -> Result<()> {
        Self::response(
            &response,
            |item| self.check(item),
            |_, v| arguments(&[*v]).map(drop),
        )
    }
}

// Retain only the original frames. A matching repeat is elided; conflicting
// copies or incomplete argument streams prevent release of the whole batch.
fn reconcile<N: Node, F>(
    output: &N,
    events: impl Iterator<Item = Result<(F, N)>>,
    digest: impl Fn(&[N]) -> Result<N::Digest>,
    mut retain: impl FnMut(F) -> Result<()>,
) -> Result<()> {
    let mut calls = HashMap::new();
    let mut ids = output.set().map_err(Into::into)?;
    for (i, row) in output.list().ok_or(Response)?.enumerate() {
        if !row.function_call()? {
            continue;
        }
        let expected = digest(&[row.value("arguments")?])?;
        let id = row.value("id")?;
        if !id.is_null() {
            id.seen(&mut ids, true).map_err(Into::into)?;
        }
        calls.insert(i, (row, expected));
    }
    let mut chunks = indexmap::IndexMap::<usize, Vec<N>>::new();
    let mut added = HashSet::new();
    let mut done = HashSet::new();
    let mut seen = HashMap::new();
    for event in events {
        let (original, e) = event?;
        let kind = e.value("type")?;
        let kind = kind.text();
        let item = e.value("item")?;
        let item_event = matches!(
            kind,
            "response.output_item.added" | "response.output_item.done"
        ) && item.is_object()
            && item.function_call()?;
        let arg_event = matches!(
            kind,
            "response.function_call_arguments.delta" | "response.function_call_arguments.done"
        );
        let index = e.value("output_index")?;
        let (valid, idx) = index.index();
        let id = e.value("item_id")?;
        if !item_event && !arg_event {
            if crate::stream::delta_channel(kind).is_some()
                && ((!index.is_null() && (!valid || idx.is_some_and(|i| calls.contains_key(&i))))
                    || (!id.is_null()
                        && (!id.is_string() || id.seen(&mut ids, false).map_err(Into::into)?)))
            {
                return Err(Conflict);
            }
            retain(original)?;
            continue;
        }
        let i = idx.filter(|_| valid).ok_or(Conflict)?;
        let (target, expected) = calls.get(&i).ok_or(Conflict)?;
        let raw = if item_event {
            for key in ["id", "call_id", "name", "namespace"] {
                let a = item.value(key)?;
                let b = target.value(key)?;
                if (a.truth()? || b.truth()?) && !a.equals_node(&b)? {
                    return Err(Conflict);
                }
            }
            item.value("arguments")?
        } else {
            let target_id = target.value("id")?;
            if !target_id.truth()? || !id.equals_node(&target_id)? {
                return Err(Conflict);
            }
            if let Some(name) = e.lookup("name")? {
                if !name.equals_node(&target.required("name")?)? {
                    return Err(Conflict);
                }
            }
            e.value(if kind.ends_with(".delta") {
                "delta"
            } else {
                "arguments"
            })?
        };
        if !raw.is_string() {
            return Err(Conflict);
        }
        if kind.ends_with(".delta") {
            if done.contains(&i) {
                return Err(Conflict);
            }
            chunks.entry(i).or_default().push(raw);
        } else if kind.ends_with(".added") {
            if !added.insert(i) {
                if !chunks[&i][0].equals_node(&raw)? {
                    return Err(Conflict);
                }
                continue;
            }
            if chunks.insert(i, vec![raw]).is_some() {
                return Err(Conflict);
            }
        } else {
            let actual = digest(&[raw])?;
            if let Some(before) = seen.get(&(i, item_event)) {
                if !N::equal_digest(before, &actual)? {
                    return Err(Conflict);
                }
                continue;
            }
            if !N::equal_digest(&actual, expected)? {
                return Err(Conflict);
            }
            if let Some(parts) = chunks.get(&i) {
                if !N::equal_digest(&digest(parts)?, expected)? {
                    return Err(Conflict);
                }
            }
            seen.insert((i, item_event), actual);
            done.insert(i);
        }
        retain(original)?;
    }
    for (i, parts) in chunks {
        if !N::equal_digest(&digest(&parts)?, &calls[&i].1)? {
            return Err(Conflict);
        }
    }
    Ok(())
}

impl ModelToolContract {
    pub fn validate_frames(&self, frames: &[Value], response: &Value) -> Result<Vec<usize>> {
        self.validate_response(response)?;
        let mut kept = vec![];
        reconcile(
            &response.get("output").ok_or(Response)?,
            frames.iter().enumerate().map(Ok),
            arguments,
            |i| {
                kept.push(i);
                Ok(())
            },
        )?;
        Ok(kept)
    }
}

#[cfg(feature = "python")]
impl From<PyErr> for ToolError {
    fn from(e: PyErr) -> Self {
        Host(e)
    }
}
#[cfg(feature = "python")]
impl<'py> CallIds for Bound<'py, PyAny> {
    type Set = Bound<'py, PySet>;
    fn set(&self) -> std::result::Result<Self::Set, Self::Error> {
        PySet::empty(self.py())
    }
    fn seen(&self, set: &mut Self::Set, add: bool) -> std::result::Result<bool, Self::Error> {
        let seen = set.contains(self)?;
        if add && !seen {
            set.add(self)?;
        }
        Ok(seen)
    }
}
#[cfg(feature = "python")]
impl Node for Bound<'_, PyAny> {
    type Digest = Self;
    fn required(&self, k: &'static str) -> Result<Self> {
        Ok(self.get_item(k)?)
    }
    fn lookup(&self, key: &'static str) -> Result<Option<Self>> {
        // Preserve malformed frame errors and use the shared cache for common fields.
        let row = self.cast::<PyDict>().map_err(PyErr::from)?;
        Ok(match key {
            "delta" => row.get_item(intern!(self.py(), "delta")),
            "output_index" => row.get_item(intern!(self.py(), "output_index")),
            _ => crate::context::View::get(self, key),
        }?)
    }
    fn index(&self) -> (bool, Option<usize>) {
        (self.is_exact_instance_of::<PyInt>(), self.extract().ok())
    }
    fn valid(&self, optional: bool) -> Result<bool> {
        Ok(self.is_instance_of::<PyString>()
            && self
                .call_method0(intern!(self.py(), "strip"))?
                .is_truthy()?
            && (optional || self.len()? <= 256))
    }
    fn equal_digest(a: &Self, b: &Self) -> Result<bool> {
        Ok(a.eq(b)?)
    }
}

#[cfg(feature = "python")]
impl ToolError {
    fn python<'py>(self, f: impl FnOnce(Self) -> PyResult<Bound<'py, PyAny>>) -> PyErr {
        if let Host(e) = self {
            return e;
        }
        match f(self) {
            Ok(e) => PyErr::from_value(e),
            Err(e) => e,
        }
    }
}
#[cfg(feature = "python")]
impl ModelToolContract {
    fn checked(&self, item: &Bound<'_, PyAny>, reject: &Bound<'_, PyAny>) -> PyResult<bool> {
        self.check(item).map_err(|e| {
            e.python(|e| match e {
                Item(reason @ "item_type_not_allowed") => {
                    reject.call1((reason, dict_field!(item.cast::<PyDict>()?, "type")))
                }
                Item(reason) => reject.call1((reason,)),
                Function(ns, name) => reject.call1((
                    "function_identity_not_allowed",
                    dict_field!(item.cast::<PyDict>()?, "type"),
                    ns,
                    name,
                )),
                _ => Err(PyValueError::new_err("Invalid model response")),
            })
        })
    }
}
#[cfg(feature = "python")]
#[pymethods]
impl ModelToolContract {
    #[new]
    #[pyo3(signature=(names,workspace=false))]
    fn py_new(names: Vec<String>, workspace: bool) -> Self {
        Self::new(names, workspace)
    }
    pub(crate) fn select<'py>(
        &self,
        tools: &Bound<'py, PyAny>,
        http: &Bound<'_, PyType>,
    ) -> PyResult<Bound<'py, PyList>> {
        let out = PyList::empty(tools.py());
        self.declarations(tools, |row| Ok(out.append(row)?))
            .map_err(|e| {
                e.python(|e| match e {
                    Request(code, msg) => http.call1((code, msg)),
                    _ => Err(PyValueError::new_err("Invalid model tool")),
                })
            })?;
        Ok(out)
    }
    #[pyo3(name = "validate_item")]
    fn py_item(&self, item: &Bound<'_, PyAny>, reject: &Bound<'_, PyAny>) -> PyResult<()> {
        self.checked(item, reject).map(drop)
    }
    #[pyo3(name = "validate_response")]
    fn py_response(
        &self,
        response: &Bound<'_, PyAny>,
        reject: &Bound<'_, PyAny>,
        arguments: &Bound<'_, PyAny>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<()> {
        Self::response(
            response,
            |item| Ok(self.checked(item, reject)?),
            |_, arg| {
                arguments.call1((arg,))?;
                Ok(())
            },
        )
        .map_err(|e| {
            e.python(|e| match e {
                Identity => error.call1((
                    "model_tool_identity_invalid",
                    "Tool output identity is missing or duplicated",
                )),
                _ => Err(PyValueError::new_err("Invalid model response")),
            })
        })
    }
    #[pyo3(name = "validate_frames")]
    fn py_frames<'py>(
        &self,
        frames: &Bound<'py, PyList>,
        response: &Bound<'py, PyDict>,
        decode: &Bound<'py, PyAny>,
        arguments: &Bound<'py, PyAny>,
        error: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyList>> {
        let py = frames.py();
        let output = response.as_any().get_item("output")?;
        output.cast::<PyList>()?;
        let events = frames.iter().map(|frame| {
            let raw = frame.cast::<PyBytes>().map_err(PyErr::from)?.as_bytes();
            let event = decode.call1((PyBytes::new(
                py,
                raw.strip_prefix(b"data: ").unwrap_or(raw).trim_ascii(),
            ),))?;
            Ok((frame, event))
        });
        let digest = |parts: &[Bound<'py, PyAny>]| {
            let raw = match parts {
                [raw] => raw.clone(),
                _ => PyString::new(py, "")
                    .call_method1(intern!(py, "join"), (PyList::new(py, parts)?,))?,
            };
            Ok(arguments.call1((raw,))?)
        };
        let retained = PyList::empty(py);
        reconcile(&output, events, digest, |frame| Ok(retained.append(frame)?))
            .map_err(|e| e.python(|_| Ok(error.clone())))?;
        Ok(retained)
    }
}

/// Codex McpToolOutput separates model context from the original receipt.
/// XCAGI only projects a single settled call. A list can supply candidates
/// before publication, but only a published contract can thin its audit data.
pub fn projection<R: crate::verification::Report>(
    row: &R,
    kind: &str,
) -> std::result::Result<Option<R>, R::Error> {
    if !row.text("status", "completed")?
        || !row.yes("success")?
        || row.marked("pending_approval")?
        || row.marked("needs_user_input")?
        || row.marked("reconciliation_required")?
    {
        return Ok(None);
    }
    let calls = row.field("tool_calls")?;
    let Some(mut items) = calls.list().filter(|it| it.len() == 1) else {
        return Ok(None);
    };
    let Some(call) = items.next().filter(|v| v.is_object()) else {
        return Ok(None);
    };
    let meta = call.field("metadata")?;
    let verification = row.field("verification")?;
    if kind == "catalog" {
        return Ok((row.marked("call_id")?
            && row.yes("verified")?
            && meta.field("verification_contract")?.yes("read_only")?
            && verification.text("status", "verified")?
            && row.field("result_manifest")?.yes("complete")?)
        .then_some(call));
    }
    if !row.yes("contract_checked")?
        || !call.text("tool_id", "employee")?
        || !call.text("status", "completed")?
    {
        return Ok(None);
    }
    if matches!(kind, "list" | "published") {
        let output = call.field("output")?;
        let data = output.field("data")?;
        if !row.yes("execution_receipt_verified")?
            || !call.text("action", "list")?
            || !output.yes("success")?
            || !data.is_list()
        {
            return Ok(None);
        }
        if kind == "published" {
            let contract = row.field("employee_execution_contract")?;
            if !row.nonempty(&["call_id"])?
                || !data.truthy()?
                || !contract.text("tool_id", "employee")?
                || !contract.text("action", "execute")?
                || !contract.marked("schema_digest")?
            {
                return Ok(None);
            }
        }
        return Ok(Some(call));
    }
    let proof = meta.field("verification")?;
    if kind == "assignment"
        && call.text("action", "execute")?
        && row.yes("verified")?
        && row.field("result_manifest")?.yes("complete")?
        && verification.yes("accepted")?
        && proof.yes("accepted")?
    {
        for check in proof.field("checks")?.list().into_iter().flatten() {
            let evidence = check.field("evidence")?;
            if check.text("source", "employee_assignment_run")?
                && check.text("status", "passed")?
                && evidence.yes("business_effect_verified")?
            {
                let delivery = evidence.field("verified_delivery")?;
                return Ok(delivery
                    .field("assignment_outputs")?
                    .is_object()
                    .then_some(delivery));
            }
        }
    }
    Ok(None)
}

#[cfg(feature = "python")]
#[pyfunction]
fn tool_projection<'py>(
    row: &Bound<'py, PyAny>,
    kind: &str,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    projection(row, kind)
}

/// Ordered public fields for authorized search hits and settled model receipts.
/// Borrow values so full audit data and original artifact references stay intact.
#[cfg(feature = "python")]
#[pyfunction]
fn tool_model_fields<'py>(row: &Bound<'py, PyAny>, kind: &str) -> PyResult<Bound<'py, PyDict>> {
    let py = row.py();
    let view = PyDict::new(py);
    macro_rules! copy {
        ($($field:ident)+) => {
            for key in [$(intern!(py, stringify!($field))),+] {
                if row.contains(key)? {
                    view.set_item(key, row.get_item(key)?)?;
                }
            }
        };
    }
    match kind {
        "employee" => {
            copy!(employee_id label department area description allowed_actions actions_status)
        }
        "verification" => {
            copy!(protocol status accepted independently_verified_steps contract_only_steps)
        }
        "call" => copy!(call_id tool_id action status cost_units),
        "catalog" | "assignment" => {
            copy!(call_id run_id task_id status success verified);
            if kind == "assignment" {
                copy!(contract_checked);
            }
            copy!(ai_cost_units_total needs_user_input pending_approval reconciliation_required);
            if kind == "assignment" {
                copy!(state_dimensions message feedback);
            }
        }
        _ => return Err(PyValueError::new_err("unknown tool model projection")),
    }
    Ok(view)
}

/// Codex ToolSearchHandler resolves registered entries before exposure. Match
/// the first exact pair before filtering, even when a component contains dots.
/// The host still reauthorizes each ranked batch against live Mod policy.
#[cfg(feature = "python")]
#[pyfunction]
fn tool_search_candidates<'py>(
    registry: &Bound<'py, PyDict>,
    exact: &Bound<'py, PyAny>,
    allowed: &Bound<'py, PyAny>,
    inline: &Bound<'py, PyAny>,
    preferred: &Bound<'py, PyAny>,
    score: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PyDict>, Bound<'py, PyDict>)> {
    let py = registry.py();
    let join = intern!(py, ".").getattr(intern!(py, "join"))?;
    let mut entries = Vec::with_capacity(registry.len());
    for (key, spec) in registry {
        let id = join.call1((&key,))?;
        if !exact.is_none() && id.eq(exact)? {
            entries = vec![(id, key, spec)];
            break;
        }
        entries.push((id, key, spec));
    }
    let candidates = PyDict::new(py);
    let rows = PyList::empty(py);
    let mut ranked = Vec::with_capacity(entries.len());
    for (id, key, spec) in entries {
        if (!allowed.is_none() && !allowed.contains(&id)?)
            || (!inline.is_none() && !inline.call1((&spec,))?.is_truthy()?)
        {
            continue;
        }
        if score.is_none() {
            candidates.set_item(key, spec)?;
        } else {
            rows.append((&id, &spec))?;
            ranked.push((id, key, spec));
        }
    }
    if score.is_none() {
        return Ok((candidates, PyDict::new(py)));
    }
    let scores = score.call1((&rows, false))?.cast_into::<PyDict>()?;
    if !inline.is_none() {
        // Prior user context can only restore an unmatched, host-approved read.
        let prior = score.call1((&rows, true))?;
        for (key, weight) in prior.cast::<PyDict>()? {
            let current = scores.get_item(&key)?;
            if weight.gt(0)? && !current.map(|v| v.is_truthy()).transpose()?.unwrap_or(false) {
                scores.set_item(key, 1)?;
            }
        }
    }
    for (id, key, spec) in ranked {
        let weight = scores.get_item(&id)?;
        let matched = weight.map(|w| w.gt(0)).transpose()?.unwrap_or(false);
        if matched || preferred.contains(id)? {
            candidates.set_item(key, spec)?;
        }
    }
    Ok((candidates, scores))
}

/// Rank the current projection using the same tie-breaks as employee discovery.
/// Keep the original pair objects and borrow the score tables, including on a
/// narrowly authorized batch drawn from a much larger catalog.
#[cfg(feature = "python")]
#[pyfunction]
fn tool_search_keys<'py>(
    items: &Bound<'py, PyDict>,
    scores: &Bound<'py, PyDict>,
    history: &Bound<'py, PyDict>,
    preferred: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let py = items.py();
    let keys: Vec<_> = items.iter().map(|(key, _)| key).collect();
    let mut ranked = Vec::with_capacity(keys.len());
    for (i, key) in keys.iter().enumerate() {
        let (tool, action): (&str, &str) = key.extract()?;
        let id = if action.is_empty() {
            key.get_item(0)?
        } else {
            intern!(py, ".").call_method1(intern!(py, "join"), (key,))?
        };
        let score = scores
            .get_item(&id)?
            .map(|v| v.extract())
            .transpose()?
            .unwrap_or(0);
        let rate = history.get_item(&id)?.map(|v| v.extract()).transpose()?;
        let rank = crate::discovery::priority(preferred.contains(&id)?, score, rate);
        ranked.push((rank, tool, action, i));
    }
    ranked.sort_unstable();
    PyList::new(py, ranked.into_iter().map(|(_, _, _, i)| &keys[i]))
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    native_functions!(m; normalize_action, tool_projection, tool_model_fields, tool_search_candidates, tool_search_keys, model_authority_override, views::tool_model_view)?;
    let aliases = PyDict::new(m.py());
    for (name, keys) in WORKFLOW {
        for k in *keys {
            aliases.set_item(k, name)?;
        }
    }
    m.add("ACTION_ALIASES", aliases)?;
    m.add(
        "CANONICAL_ACTIONS",
        PySet::new(m.py(), WORKFLOW.iter().map(|pair| pair.0))?,
    )?;
    m.add_class::<ModelToolContract>()
}

// Validate raw JSON recursively before comparison. Never round a large integer
// through a float or accept a second occurrence of a decoded object key.
#[derive(PartialEq)]
enum Arg {
    Literal(String),
    Float(u64),
    Text(String),
    Array(Vec<Arg>),
    Object(indexmap::IndexMap<String, Arg>),
}

impl Arg {
    fn parse(input: &RawValue, depth: u8) -> serde_json::Result<Self> {
        use serde::de::Error;
        let next = depth
            .checked_sub(1)
            .ok_or_else(|| serde_json::Error::custom("argument nesting"))?;
        struct Object(u8);
        impl<'de> serde::de::Visitor<'de> for Object {
            type Value = Arg;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON object")
            }
            fn visit_map<M: serde::de::MapAccess<'de>>(
                self,
                mut map: M,
            ) -> std::result::Result<Arg, M::Error> {
                let mut fields = indexmap::IndexMap::new();
                while let Some((key, value)) = map.next_entry::<String, &RawValue>()? {
                    let child = Arg::parse(value, self.0).map_err(M::Error::custom)?;
                    if fields.insert(key, child).is_some() {
                        return Err(M::Error::custom("duplicate key"));
                    }
                }
                Ok(Arg::Object(fields))
            }
        }
        let raw = input.get();
        match raw.as_bytes()[0] {
            b'{' => serde::Deserializer::deserialize_map(
                &mut serde_json::Deserializer::from_str(raw),
                Object(next),
            ),
            b'[' => serde_json::from_str::<Vec<&RawValue>>(raw)?
                .into_iter()
                .map(|v| Self::parse(v, next))
                .collect::<serde_json::Result<_>>()
                .map(Self::Array),
            b'"' => serde_json::from_str(raw).map(Self::Text),
            b'-' | b'0'..=b'9' if raw.contains(['.', 'e', 'E']) => {
                let n = raw.parse::<f64>().map_err(serde_json::Error::custom)?;
                if !n.is_finite() {
                    return Err(serde_json::Error::custom("non-finite number"));
                }
                Ok(Self::Float(n.to_bits()))
            }
            _ => Ok(Self::Literal(
                if raw == "-0" { "0" } else { raw }.to_owned(),
            )),
        }
    }
}
fn arguments(parts: &[&Value]) -> Result<Arg> {
    let mut input = String::new();
    for part in parts {
        input.push_str(part.as_str().ok_or(Arguments)?);
    }
    match serde_json::from_str::<&RawValue>(&input).and_then(|v| Arg::parse(v, 128)) {
        Ok(obj @ Arg::Object(_)) => Ok(obj),
        _ => Err(Arguments),
    }
}

#[test]
fn reject_ambiguous_arguments_before_releasing_frames() {
    use serde_json::json;
    let tools = ModelToolContract::new(vec!["read".into()], false);
    let declarations = json!([{"type":"function","name":"view_image"},{"type":"function","name":"mcp__xcmax__read"}]);
    assert_eq!(
        tools.select_tools(&declarations).unwrap(),
        vec![&declarations[1]]
    );
    let args = r#"{"a":9911111111111111111111111111111111}"#;
    let mut response = json!({"status":"completed","output":[{"type":"function_call","name":"read","namespace":MCP,"id":"i","call_id":"c","arguments":args}]});
    let frame = json!({"type":"response.function_call_arguments.done","item_id":"i","output_index":0,"arguments":args});
    let mut frames = vec![frame.clone(), frame];
    assert_eq!(tools.validate_frames(&frames, &response).unwrap(), [0]);
    frames[1]["arguments"] = json!(args.replace('1', "2"));
    assert!(matches!(
        tools.validate_frames(&frames, &response),
        Err(Conflict)
    ));
    response["output"][0]["arguments"] = json!(r#"{"a":[{"k":1,"\u006b":2}]}"#);
    assert!(matches!(tools.validate_response(&response), Err(Arguments)));
}

// Follow Codex's exact registered ToolName for MCP. Only XCAGI workflow
// operations participate in the host's action vocabulary.
const WORKFLOW: &[(&str, &[&str])] = &[
    ("view", &[]),
    ("list", &[]),
    ("query", &["查找", "查询", "搜索", "search", "find"]),
    ("create", &["add", "新增", "添加", "create"]),
    ("update", &["modify", "edit", "更新"]),
    ("delete", &["删除", "remove", "del"]),
    (
        "batch_delete",
        &["删除批量", "batch-delete", "batch_delete"],
    ),
    ("import", &["导入"]),
    ("export", &["导出"]),
    ("analyze", &["分析"]),
    ("extract", &["提取"]),
    ("preview", &[]),
    ("execute", &["执行", "exec", "run"]),
    ("read", &["读取", "读", "read"]),
    ("write", &["写入", "写", "write"]),
];

pub fn workflow_action(tool: &str, action: &str, nested: &str) -> String {
    fn canonical(s: &str) -> Option<&'static str> {
        WORKFLOW
            .iter()
            .find(|(name, aliases)| *name == s || aliases.contains(&s))
            .map(|x| x.0)
    }
    let raw = crate::runtime_receipts::trim(action);
    if tool.starts_with("mcp__") {
        return raw.to_owned();
    }
    if raw.is_empty() {
        return "view".to_owned();
    }
    let lower = raw.to_lowercase();
    canonical(&lower)
        .or_else(|| canonical(&crate::runtime_receipts::trim(nested).to_lowercase()))
        .map_or(lower, str::to_owned)
}

#[cfg(feature = "python")]
#[pyfunction(signature=(action, params=None, *, tool_id=""))]
fn normalize_action(
    action: &Bound<'_, PyAny>,
    params: Option<&Bound<'_, PyAny>>,
    tool_id: &str,
) -> PyResult<String> {
    let mcp = tool_id.starts_with("mcp__");
    if !mcp && !action.is_truthy()? {
        return Ok("view".into());
    }
    let raw = action.str()?;
    let outer = workflow_action(tool_id, raw.to_str()?, "");
    if let Some(p) = params.filter(|_| !mcp && !WORKFLOW.iter().any(|(s, _)| *s == outer)) {
        if p.is_truthy()? {
            let nested = p.call_method1("get", ("action",))?;
            if nested.is_truthy()? {
                return Ok(workflow_action(
                    tool_id,
                    raw.to_str()?,
                    nested.str()?.to_str()?,
                ));
            }
        }
    }
    Ok(outer)
}

#[test]
fn workflow_names_are_distinct_from_provider_names() {
    assert_eq!(workflow_action("mcp__sales", " Run ", "delete"), "Run");
    assert_eq!(workflow_action("sales", "Run", "delete"), "execute");
    assert_eq!(
        workflow_action("sales", "other", " 删除批量 "),
        "batch_delete"
    );
    assert_eq!(workflow_action("sales", "", "delete"), "view");
}
