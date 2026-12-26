//! Codex 0.171.0 core/src/tools/router.rs::exposes_tool, restricted to XCAGI's
//! bound MCP functions and native progress. Never normalize a provider's call id.
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyDict, PyList, PySet, PyString, PyType},
};
use std::collections::HashSet;

const MCP: &str = "mcp__xcmax";
const UNKNOWN: &str = "unrecognized";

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

macro_rules! field {
    ($row:ident,$key:literal) => {{
        let py = $row.py();
        $row.get_item(intern!(py, $key))?
            .unwrap_or_else(|| py.None().into_bound(py))
    }};
}

fn text<'a>(value: &'a Bound<'_, PyAny>) -> &'a str {
    value.extract::<&str>().unwrap_or(UNKNOWN)
}

#[pyclass(frozen, module = "xcagi_core")]
struct ModelToolContract {
    bound: HashSet<String>,
}

impl ModelToolContract {
    fn allowed(&self, ns: &str, name: &str) -> bool {
        match ns {
            "" => {
                name == "update_plan"
                    || name
                        .strip_prefix("mcp__xcmax__")
                        .is_some_and(|n| self.bound.contains(n))
            }
            MCP => self.bound.contains(name),
            _ => false,
        }
    }

    fn check<'a, 'py>(
        &self,
        item: &'a Bound<'py, PyAny>,
        reject: &Bound<'_, PyAny>,
    ) -> PyResult<Option<&'a Bound<'py, PyDict>>> {
        let Ok(row) = item.cast::<PyDict>() else {
            return Err(PyErr::from_value(reject.call1(("item_not_object",))?));
        };
        let kind = field!(row, "type");
        if !kind.is_instance_of::<PyString>() {
            return Err(PyErr::from_value(reject.call1(("item_type_not_string",))?));
        }
        match text(&kind) {
            "message" | "reasoning" | "compaction" => return Ok(None),
            "function_call" => (),
            _ => {
                return Err(PyErr::from_value(
                    reject.call1(("item_type_not_allowed", kind))?,
                ))
            }
        }
        let raw_name = field!(row, "name");
        let name = text(&raw_name);
        let namespace = field!(row, "namespace");
        let ns = (!namespace.is_none()).then(|| text(&namespace));
        if raw_name.is_instance_of::<PyString>() && self.allowed(ns.unwrap_or(""), name) {
            return Ok(Some(row));
        }
        let public_ns = ns.map(|n| if matches!(n, "" | MCP) { n } else { UNKNOWN });
        let public_name = if local(name) || self.allowed("", name) || self.allowed(MCP, name) {
            name
        } else {
            UNKNOWN
        };
        Err(PyErr::from_value(reject.call1((
            "function_identity_not_allowed",
            kind,
            public_ns,
            public_name,
        ))?))
    }
}

#[pymethods]
impl ModelToolContract {
    #[new]
    fn new(names: Vec<String>) -> Self {
        Self {
            bound: names.into_iter().collect(),
        }
    }

    /// Keep original dictionaries, declarations and parameter schemas, in order.
    fn select<'py>(
        &self,
        tools: &Bound<'py, PyAny>,
        http: &Bound<'_, PyType>,
    ) -> PyResult<Bound<'py, PyList>> {
        let reject =
            |status: u16, detail: &str| Err(PyErr::from_value(http.call1((status, detail))?));
        let Ok(tools) = tools.cast::<PyList>() else {
            return reject(400, "Invalid model tool list");
        };
        let selected = PyList::empty(tools.py());
        for tool in tools.iter() {
            let Ok(row) = tool.cast::<PyDict>() else {
                return reject(400, "Invalid model tool");
            };
            let name = row.get_item(intern!(row.py(), "name"))?;
            if name
                .as_ref()
                .is_some_and(|n| !n.is_instance_of::<PyString>())
            {
                return reject(400, "Invalid model tool");
            }
            let name = name.as_ref().map(text).unwrap_or("");
            match text(&field!(row, "type")) {
                "function" if local(name) => continue,
                "function" if self.allowed("", name) => (),
                "namespace" if name == MCP => {
                    let children = field!(row, "tools");
                    let Ok(children) = children.cast::<PyList>() else {
                        return reject(400, "Invalid model tool namespace");
                    };
                    let mut allowed = true;
                    for child in children.iter() {
                        let Ok(child) = child.cast::<PyDict>() else {
                            return reject(400, "Invalid model tool namespace");
                        };
                        let child_name = field!(child, "name");
                        allowed &= text(&field!(child, "type")) == "function"
                            && child_name.is_instance_of::<PyString>()
                            && self.allowed(MCP, text(&child_name));
                    }
                    if !allowed {
                        return reject(403, "Only bound MCP functions are allowed");
                    }
                }
                _ => return reject(403, "Only approved runtime tools are allowed"),
            }
            selected.append(row)?;
        }
        Ok(selected)
    }

    fn validate_item(&self, item: &Bound<'_, PyAny>, reject: &Bound<'_, PyAny>) -> PyResult<()> {
        self.check(item, reject).map(|_| ())
    }

    fn validate_response(
        &self,
        response: &Bound<'_, PyAny>,
        reject: &Bound<'_, PyAny>,
        arguments: &Bound<'_, PyAny>,
        error: &Bound<'_, PyType>,
    ) -> PyResult<()> {
        let invalid = || PyValueError::new_err("Invalid model response");
        let row = response.cast::<PyDict>().map_err(|_| invalid())?;
        let Some(output) = row.get_item(intern!(row.py(), "output"))? else {
            return Ok(());
        };
        let output = output.cast::<PyList>().map_err(|_| invalid())?;
        let complete = text(&field!(row, "status")) == "completed";
        let calls = PySet::empty(row.py())?;
        let items = PySet::empty(row.py())?;
        for entry in output.iter() {
            let Some(call) = self.check(&entry, reject)? else {
                continue;
            };
            if !complete {
                continue;
            }
            arguments.call1((field!(call, "arguments"),))?;
            for (id, seen, optional) in [
                (field!(call, "call_id"), &calls, false),
                (field!(call, "id"), &items, true),
            ] {
                if optional && id.is_none() {
                    continue;
                }
                if !id.is_instance_of::<PyString>()
                    || !id.call_method0(intern!(id.py(), "strip"))?.is_truthy()?
                    || !optional && id.len()? > 256
                    || seen.contains(&id)?
                {
                    return Err(PyErr::from_value(error.call1((
                        "model_tool_identity_invalid",
                        "Tool output identity is missing or duplicated",
                    ))?));
                }
                seen.add(id)?;
            }
        }
        Ok(())
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ModelToolContract>()
}
