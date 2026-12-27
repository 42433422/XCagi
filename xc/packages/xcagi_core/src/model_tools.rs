//! Codex 0.171.0 core/src/tools/router.rs::exposes_tool, restricted to XCAGI's
//! bound MCP functions and native progress. Never normalize a provider's call id.
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyBytes, PyDict, PyInt, PyList, PySet, PyString, PyType},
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

fn text<'a>(value: &'a Bound<'_, PyAny>) -> &'a str {
    value.extract::<&str>().unwrap_or(UNKNOWN)
}

#[pyclass(frozen, module = "xcagi_core")]
pub(crate) struct ModelToolContract {
    bound: HashSet<String>,
    workspace: bool,
}

impl ModelToolContract {
    fn allowed(&self, ns: &str, name: &str) -> bool {
        match ns {
            "" => {
                name == "update_plan"
                    || self.workspace && matches!(name, "exec_command" | "write_stdin")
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
        let kind = dict_field!(row, "type");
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
        let raw_name = dict_field!(row, "name");
        let name = text(&raw_name);
        let namespace = dict_field!(row, "namespace");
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
    #[pyo3(signature=(names, workspace=false))]
    fn new(names: Vec<String>, workspace: bool) -> Self {
        Self {
            bound: names.into_iter().collect(),
            workspace,
        }
    }

    /// Keep original dictionaries, declarations and parameter schemas, in order.
    pub(crate) fn select<'py>(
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
            match text(&dict_field!(row, "type")) {
                "function" if local(name) => continue,
                "function" if self.allowed("", name) => (),
                "namespace" if name == MCP => {
                    let children = dict_field!(row, "tools");
                    let Ok(children) = children.cast::<PyList>() else {
                        return reject(400, "Invalid model tool namespace");
                    };
                    let mut allowed = true;
                    for child in children.iter() {
                        let Ok(child) = child.cast::<PyDict>() else {
                            return reject(400, "Invalid model tool namespace");
                        };
                        let child_name = dict_field!(child, "name");
                        allowed &= text(&dict_field!(child, "type")) == "function"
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
        let complete = text(&dict_field!(row, "status")) == "completed";
        let calls = PySet::empty(row.py())?;
        let items = PySet::empty(row.py())?;
        for entry in output.iter() {
            let Some(call) = self.check(&entry, reject)? else {
                continue;
            };
            if !complete {
                continue;
            }
            arguments.call1((dict_field!(call, "arguments"),))?;
            for (id, seen, optional) in [
                (dict_field!(call, "call_id"), &calls, false),
                (dict_field!(call, "id"), &items, true),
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

    /// Reconcile the original buffered frames against the terminal snapshot
    /// before releasing a single proposal. Use the same strict decoder and
    /// argument digest as the non-streamed path (including large JSON numbers).
    fn validate_frames<'py>(
        &self,
        frames: &Bound<'py, PyList>,
        response: &Bound<'py, PyDict>,
        decode: &Bound<'py, PyAny>,
        arguments: &Bound<'py, PyAny>,
        error: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyList>> {
        let py = frames.py();
        let conflict = || PyErr::from_value(error.clone());
        let field = |row: &Bound<'py, PyDict>, key: &str| {
            Ok::<_, PyErr>(
                row.get_item(key)?
                    .unwrap_or_else(|| py.None().into_bound(py)),
            )
        };
        let output = response.as_any().get_item("output")?;
        let mut calls = std::collections::HashMap::new();
        let ids = PySet::empty(py)?;
        for (i, row) in output.cast::<PyList>()?.iter().enumerate() {
            let item = row.cast_into::<PyDict>()?;
            if !dict_field!(&item, "type").eq("function_call")? {
                continue;
            }
            let digest = arguments.call1((dict_field!(&item, "arguments"),))?;
            let id = dict_field!(&item, "id");
            if !id.is_none() {
                ids.add(id)?;
            }
            calls.insert(i, (item, digest));
        }
        let retained = PyList::empty(py);
        let mut chunks = indexmap::IndexMap::<usize, Bound<PyList>>::new();
        let mut done = HashSet::new();
        let mut seen = std::collections::HashMap::<(usize, String), Bound<PyAny>>::new();
        let assembled = |parts: &Bound<'py, PyList>| {
            arguments.call1((PyString::new(py, "").call_method1(intern!(py, "join"), (parts,))?,))
        };
        for frame in frames {
            let raw = frame.cast::<PyBytes>()?.as_bytes();
            let event = decode.call1((PyBytes::new(
                py,
                raw.strip_prefix(b"data: ").unwrap_or(raw).trim_ascii(),
            ),))?;
            let e = event.cast::<PyDict>()?;
            let kind = dict_field!(e, "type");
            let kind = text(&kind);
            let item = dict_field!(e, "item");
            let item_event = matches!(
                kind,
                "response.output_item.added" | "response.output_item.done"
            ) && item.is_instance_of::<PyDict>()
                && dict_field!(item.cast::<PyDict>()?, "type").eq("function_call")?;
            let arg_event = matches!(
                kind,
                "response.function_call_arguments.delta" | "response.function_call_arguments.done"
            );
            let index = dict_field!(e, "output_index");
            let valid = index.is_exact_instance_of::<PyInt>();
            let idx = index.extract::<usize>().ok();
            let id = dict_field!(e, "item_id");
            if !item_event && !arg_event {
                if crate::stream::delta_channel(kind).is_some()
                    && ((!index.is_none()
                        && (!valid || idx.is_some_and(|i| calls.contains_key(&i))))
                        || (!id.is_none()
                            && (!id.is_instance_of::<PyString>() || ids.contains(&id)?)))
                {
                    return Err(conflict());
                }
                retained.append(frame)?;
                continue;
            }
            let i = idx.filter(|_| valid).ok_or_else(conflict)?;
            let (target, expected) = calls.get(&i).ok_or_else(conflict)?;
            let raw = if item_event {
                let item = item.cast::<PyDict>()?;
                for key in ["id", "call_id", "name", "namespace"] {
                    let (a, b) = (field(item, key)?, field(target, key)?);
                    if (a.is_truthy()? || b.is_truthy()?) && !a.eq(&b)? {
                        return Err(conflict());
                    }
                }
                dict_field!(&item, "arguments")
            } else {
                let target_id = dict_field!(target, "id");
                if !target_id.is_truthy()?
                    || !id.eq(target_id)?
                    || e.contains("name")?
                        && !dict_field!(e, "name").eq(target.as_any().get_item("name")?)?
                {
                    return Err(conflict());
                }
                field(
                    e,
                    if kind.ends_with(".delta") {
                        "delta"
                    } else {
                        "arguments"
                    },
                )?
            };
            if !raw.is_instance_of::<PyString>() {
                return Err(conflict());
            }
            if kind.ends_with(".delta") {
                if done.contains(&i) {
                    return Err(conflict());
                }
                chunks
                    .entry(i)
                    .or_insert_with(|| PyList::empty(py))
                    .append(raw)?;
            } else {
                let added = kind.ends_with(".added");
                let digest = if added { raw } else { arguments.call1((raw,))? };
                if let Some(before) = seen.insert((i, kind.to_owned()), digest.clone()) {
                    if !before.eq(&digest)? {
                        return Err(conflict());
                    }
                    continue;
                }
                if added {
                    if chunks.insert(i, PyList::new(py, [digest])?).is_some() {
                        return Err(conflict());
                    }
                } else {
                    if !digest.eq(expected)? {
                        return Err(conflict());
                    }
                    if let Some(parts) = chunks.get(&i) {
                        if !assembled(parts)?.eq(expected)? {
                            return Err(conflict());
                        }
                    }
                    done.insert(i);
                }
            }
            retained.append(frame)?;
        }
        for (i, parts) in chunks {
            if !assembled(&parts)?.eq(&calls[&i].1)? {
                return Err(conflict());
            }
        }
        Ok(retained)
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ModelToolContract>()
}
