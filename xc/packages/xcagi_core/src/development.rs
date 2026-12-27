//! A completed shell call is insufficient for development delivery. Select
//! the active SQL evidence, then check the independent native pytest report.
use crate::employee::requested_employee;
use crate::verification::{child, text, Row};
use pyo3::{
    exceptions::PyValueError,
    intern,
    prelude::*,
    types::{PyDict, PyList, PyString, PyTuple},
};
use std::collections::HashSet;

type Value<'py> = Bound<'py, PyAny>;
type Action = (&'static str, &'static str);
const TOOLS: [Action; 3] = [
    ("fhd-core-maintainer", "write_file"),
    ("fhd-core-maintainer", "run_pytest"),
    ("vibe-coding-maintainer", "read_file"),
];

#[pyfunction]
fn development_action(params: &Row<'_>, owner: &Value<'_>) -> PyResult<Action> {
    let mut employee = requested_employee(params)?;
    let Ok(payload) = dict_field!(params, "input").cast_into::<PyDict>() else {
        return Ok(("", ""));
    };
    if !dict_field!(&payload, "handler").eq(intern!(params.py(), "specialized"))? {
        return Ok(("", ""));
    }
    let skill = dict_field!(&payload, "management_skill_id");
    if skill.is_truthy()? {
        if !skill.is_instance_of::<PyString>() || owner.call1((&skill,))?.ne(&employee)? {
            return Ok(("", ""));
        }
        employee = skill;
    }
    let tool = dict_field!(&payload, "tool");
    if tool.is_truthy()? {
        let name = tool.str()?.call_method0(intern!(params.py(), "strip"))?;
        if let (Ok(id), Ok(action)) = (employee.extract::<&str>(), name.extract::<&str>()) {
            return Ok(TOOLS
                .into_iter()
                .find(|pair| *pair == (id, action))
                .unwrap_or_default());
        }
    }
    Ok(("", ""))
}

#[pyfunction]
fn development_rows<'py>(rows: &Value<'py>, owner: &Value<'py>) -> PyResult<Vec<Row<'py>>> {
    let delivery = |row: &Row<'py>| -> PyResult<bool> {
        let id = dict_field!(row, "tool_id");
        let action = dict_field!(row, "action");
        match (id.extract::<&str>(), action.extract::<&str>()) {
            (Ok("super_employee"), Ok("develop")) => Ok(true),
            (Ok("employee"), Ok("execute")) => {
                let params = dict_field!(row, "params");
                if !params.is_truthy()? {
                    return Ok(false);
                }
                let (_, tool) = development_action(params.cast::<PyDict>()?, owner)?;
                Ok(!tool.is_empty())
            }
            _ => Ok(false),
        }
    };
    let mut selected = vec![];
    for item in rows.try_iter()? {
        let row = item?.cast_into::<PyDict>()?;
        if delivery(&row)? {
            selected.push(row);
            continue;
        }
        let receipt = dict_field!(&row, "receipt");
        if !receipt.is_truthy()? {
            continue;
        }
        let calls = receipt.call_method1(intern!(row.py(), "get"), ("tool_calls",))?;
        if !calls.is_truthy()? {
            continue;
        }
        for call in calls.try_iter()? {
            if let Ok(call) = call?.cast::<PyDict>() {
                if delivery(call)? {
                    selected.push(row);
                    break;
                }
            }
        }
    }
    Ok(selected)
}

#[pyfunction]
fn development_deliveries<'py>(
    run: &Value<'py>,
    active_steps: &Value<'py>,
    owner: &Value<'py>,
    write_versions: &Value<'py>,
    accepted: &Value<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let py = run.py();
    let latest = PyDict::new(py);
    let complete = intern!(py, "completed");
    let positions = PyDict::new(py);
    let position = |id: Value<'py>| positions.as_any().get_item(id);
    let mut candidates = vec![];
    let writes = PyList::empty(py);
    let mut employee = false;
    for (index, call) in run
        .getattr(intern!(py, "tool_calls"))?
        .try_iter()?
        .enumerate()
    {
        let call = call?;
        let step_id = call.getattr(intern!(py, "step_id"))?;
        let id = call.getattr(intern!(py, "call_id"))?;
        latest.set_item(&step_id, &id)?;
        positions.set_item(&id, index)?;
        let tool_id = call.getattr(intern!(py, "tool_id"))?;
        let action = call.getattr(intern!(py, "action"))?;
        let tool = if tool_id.eq(intern!(py, "employee"))? && action.eq(intern!(py, "execute"))? {
            let (_, tool) = development_action(
                call.getattr(intern!(py, "params"))?.cast::<PyDict>()?,
                owner,
            )?;
            if tool.is_empty() {
                continue;
            }
            employee = true;
            if tool == "write_file" {
                writes.append(&call)?
            }
            tool
        } else if tool_id.eq(intern!(py, "super_employee"))? && action.eq(intern!(py, "develop"))? {
            "engineering"
        } else {
            continue;
        };
        candidates.push((step_id, id, call, tool));
    }

    // All historical writes must settle before a later version may win.
    let versions = if employee {
        write_versions.call1((run, writes))?.cast_into::<PyDict>()?
    } else {
        PyDict::new(py)
    };
    let active = PyDict::new(py);
    for item in active_steps.call1((run,))?.try_iter()? {
        let step = item?;
        active.set_item(step.getattr(intern!(py, "step_id"))?, step)?;
    }
    let selected = PyDict::new(py);
    for (step_id, id, call, tool) in candidates {
        let Some(step) = active.get_item(&step_id)? else {
            continue;
        };
        if !latest.as_any().get_item(step_id)?.eq(&id)? {
            continue;
        }
        if !call.getattr(intern!(py, "status"))?.eq(complete)?
            || !step.getattr(intern!(py, "status"))?.eq(complete)?
            || !accepted.call1((run, &step, &call))?.is_truthy()?
        {
            return Err(PyValueError::new_err(
                "active development delivery has no valid original report",
            ));
        }
        let key = match tool {
            "engineering" => ("engineering", id),
            "run_pytest" => {
                let meta = call
                    .getattr(intern!(py, "metadata"))?
                    .cast_into::<PyDict>()?;
                let contract =
                    child(&meta, "verification_contract")?.unwrap_or_else(|| PyDict::new(py));
                let frozen = child(&contract, "development")?.unwrap_or_else(|| PyDict::new(py));
                let files = frozen
                    .get_item(intern!(py, "test_files"))?
                    .unwrap_or_else(|| PyList::empty(py).into_any());
                (
                    "pytest",
                    PyTuple::new(py, files.extract::<Vec<Value<'_>>>()?)?.into_any(),
                )
            }
            _ => {
                let name = call
                    .getattr(intern!(py, "params"))?
                    .get_item(intern!(py, "input"))?
                    .get_item(intern!(py, "params"))?
                    .get_item(intern!(py, "path"))?;
                if let Some(version) = versions.get_item(&name)? {
                    let latest_id = version.get_item(1)?.getattr(intern!(py, "call_id"))?;
                    if position(latest_id)?.gt(position(id)?)? {
                        continue;
                    }
                }
                ("file", name)
            }
        };
        selected.set_item(key, (step, call))?;
    }
    if selected.is_empty() {
        return Err(PyValueError::new_err(
            "the original active plan has no development delivery",
        ));
    }
    Ok(selected.values())
}

// Attribute and text decoding stays with defusedxml. Only direct properties
// count; nested suites cannot smuggle unreported cases into a passing report.
fn properties<'py>(parent: &Value<'py>, name: &str) -> PyResult<Vec<Value<'py>>> {
    let mut values = vec![];
    let groups = parent.call_method1("findall", ("properties",))?;
    for group in groups.try_iter()? {
        let items = group?.call_method1("findall", ("property",))?;
        for item in items.try_iter()? {
            let fields = item?
                .getattr(intern!(parent.py(), "attrib"))?
                .cast_into::<PyDict>()?;
            if text(&fields, "name", name)? {
                values.push(
                    fields
                        .get_item("value")?
                        .unwrap_or_else(|| intern!(fields.py(), "").clone().into_any()),
                );
            }
        }
    }
    Ok(values)
}

#[pyfunction]
fn development_junit<'py>(
    document: &Value<'py>,
    test_files: Vec<String>,
    loads: &Value<'py>,
) -> PyResult<Vec<String>> {
    let py = document.py();
    let cases = document
        .call_method1("findall", (".//testcase",))?
        .cast_into::<PyList>()?;
    let failed = || PyValueError::new_err("native pytest did not pass every collected case");
    if cases.is_empty() {
        return Err(failed());
    }
    for case in cases.iter() {
        for tag in ["failure", "error", "skipped"] {
            if !case.call_method1(intern!(py, "find"), (tag,))?.is_none() {
                return Err(failed());
            }
        }
    }
    let totals = || PyValueError::new_err("native pytest suite totals contradict collected cases");
    let suite = |element: &Value<'py>, count: usize, optional: bool| -> PyResult<()> {
        let fields = element.getattr("attrib")?.cast_into::<PyDict>()?;
        for (key, expected) in [
            ("tests", count.to_string().as_str()),
            ("failures", "0"),
            ("errors", "0"),
            ("skipped", "0"),
        ] {
            if (!optional || fields.contains(key)?) && !text(&fields, key, expected)? {
                return Err(totals());
            }
        }
        Ok(())
    };
    let tag = document.getattr("tag")?;
    let suites = if tag.eq("testsuite")? {
        vec![document.clone()]
    } else if tag.eq("testsuites")? {
        suite(document, cases.len(), true)?;
        document
            .call_method1("findall", ("testsuite",))?
            .extract::<Vec<Value<'_>>>()?
    } else {
        return Err(totals());
    };
    let mut count = 0;
    let mut manifests = Vec::new();
    for item in suites {
        let n = item.call_method1("findall", ("testcase",))?.len()?;
        count += n;
        suite(&item, n, false)?;
        manifests.extend(properties(&item, "xcagi_development_cases")?);
    }
    if count != cases.len() {
        return Err(totals());
    }
    let [manifest] = manifests.as_slice() else {
        return Err(PyValueError::new_err(
            "native pytest collection evidence is unavailable",
        ));
    };
    let collected = loads.call1((manifest,))?;
    let mut nodes = Vec::with_capacity(count);
    for case in cases.iter() {
        let missing = || PyValueError::new_err("native pytest case identity is unavailable");
        let values = properties(&case, "xcagi_development_nodeid")?;
        let [id] = values.as_slice() else {
            return Err(missing());
        };
        if !id.is_truthy()? {
            return Err(missing());
        }
        nodes.push(id.extract::<String>()?);
    }
    let mut ids: HashSet<_> = nodes.iter().map(String::as_str).collect();
    let files: HashSet<_> = nodes
        .iter()
        .map(|node| node.split_once("::").map_or(node.as_str(), |p| p.0))
        .collect();
    let changed = || PyValueError::new_err("native pytest collection was reduced or changed");
    let Ok(collected) = collected.cast::<PyList>() else {
        return Err(changed());
    };
    if collected.len() != count
        || ids.len() != count
        || test_files
            .iter()
            .map(String::as_str)
            .collect::<HashSet<_>>()
            != files
    {
        return Err(changed());
    }
    for id in collected.iter() {
        if !id.extract::<&str>().is_ok_and(|s| ids.remove(s)) {
            return Err(changed());
        }
    }
    Ok(nodes)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("DEVELOPMENT_ACTIONS", PyTuple::new(m.py(), TOOLS)?)?;
    m.add_function(wrap_pyfunction!(development_junit, m)?)?;
    m.add_function(wrap_pyfunction!(development_action, m)?)?;
    m.add_function(wrap_pyfunction!(development_rows, m)?)?;
    m.add_function(wrap_pyfunction!(development_deliveries, m)?)
}
