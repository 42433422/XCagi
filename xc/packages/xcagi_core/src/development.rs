//! A completed shell call is insufficient for development delivery. Select
//! the active SQL evidence, then check the independent native pytest report.
use crate::context::View;
use roxmltree::{Document, Node};
use std::collections::HashSet;

pub type Action = (&'static str, &'static str);
pub const TOOLS: [Action; 3] = [
    ("fhd-core-maintainer", "write_file"),
    ("fhd-core-maintainer", "run_pytest"),
    ("vibe-coding-maintainer", "read_file"),
];

/// The caller resolves the roster for the authenticated employee. A skill
/// name alone never grants access to a development action.
pub fn action<V: View>(
    params: &V,
    employee: V,
    owner_matches: impl FnOnce(&V, &V) -> Result<bool, V::Error>,
    tool_name: impl FnOnce(&V) -> Result<V, V::Error>,
) -> Result<Action, V::Error> {
    let payload = params.field("input")?;
    if !payload.is_object() || !payload.field("handler")?.equals("specialized")? {
        return Ok(Action::default());
    }
    let skill = payload.field("management_skill_id")?;
    let employee = if skill.truthy()? {
        if !skill.is_string() || !owner_matches(&skill, &employee)? {
            return Ok(Action::default());
        }
        skill
    } else {
        employee
    };
    let tool = payload.field("tool")?;
    if !tool.truthy()? {
        return Ok(Action::default());
    }
    let name = tool_name(&tool)?;
    let action = name
        .string()
        .unwrap_or_default()
        .trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'));
    Ok(TOOLS
        .into_iter()
        .find(|&(id, key)| Some(id) == employee.string() && key == action)
        .unwrap_or_default())
}

const FAILED: &str = "native pytest did not pass every collected case";
const TOTALS: &str = "native pytest suite totals contradict collected cases";
const MANIFEST: &str = "native pytest collection evidence is unavailable";
const MISSING: &str = "native pytest case identity is unavailable";
const CHANGED: &str = "native pytest collection was reduced or changed";

fn tag(node: Node<'_, '_>, name: &str) -> bool {
    node.has_tag_name(name) && node.tag_name().namespace().is_none()
}

fn properties<'a>(node: Node<'a, '_>, name: &'static str) -> impl Iterator<Item = &'a str> {
    node.children()
        .filter(|n| tag(*n, "properties"))
        .flat_map(|n| n.children())
        .filter(move |n| tag(*n, "property") && n.attribute("name") == Some(name))
        .map(|n| n.attribute("value").unwrap_or_default())
}

/// Direct children alone contribute to totals. Reject nested suites, hidden
/// failures, duplicate node IDs, and a changed or reduced collection.
pub fn junit(xml: &[u8], test_files: &[String]) -> Result<Vec<String>, &'static str> {
    let source = std::str::from_utf8(xml).map_err(|_| "invalid pytest XML encoding")?;
    let document = Document::parse_with_options(
        source,
        roxmltree::ParsingOptions {
            allow_dtd: false,
            nodes_limit: 1_000_000,
            ..Default::default()
        },
    )
    .map_err(|_| "invalid native pytest XML")?;
    let root = document.root_element();
    let cases: Vec<_> = root.descendants().filter(|n| tag(*n, "testcase")).collect();
    if cases.is_empty()
        || cases.iter().any(|n| {
            n.children()
                .any(|c| ["failure", "error", "skipped"].iter().any(|t| tag(c, t)))
        })
    {
        return Err(FAILED);
    }
    let totals = |suite: Node<'_, '_>, count: usize, optional: bool| {
        for (key, expected) in [
            ("tests", count.to_string().as_str()),
            ("failures", "0"),
            ("errors", "0"),
            ("skipped", "0"),
        ] {
            match suite.attribute(key) {
                None if optional => (),
                Some(v) if v == expected => (),
                _ => return Err(TOTALS),
            }
        }
        Ok(())
    };
    let suites = if tag(root, "testsuite") {
        vec![root]
    } else if tag(root, "testsuites") {
        totals(root, cases.len(), true)?;
        root.children().filter(|n| tag(*n, "testsuite")).collect()
    } else {
        return Err(TOTALS);
    };
    let mut count = 0;
    for suite in &suites {
        let n = suite.children().filter(|n| tag(*n, "testcase")).count();
        totals(*suite, n, false)?;
        count += n;
    }
    if count != cases.len() {
        return Err(TOTALS);
    }
    let mut manifests = suites
        .into_iter()
        .flat_map(|s| properties(s, "xcagi_development_cases"));
    let manifest = manifests.next().ok_or(MANIFEST)?;
    if manifests.next().is_some() {
        return Err(MANIFEST);
    }
    let collected: Vec<String> = serde_json::from_str(manifest).map_err(|_| CHANGED)?;
    let mut nodes = Vec::with_capacity(count);
    for case in cases {
        let mut ids = properties(case, "xcagi_development_nodeid");
        let id = ids.next().filter(|id| !id.is_empty()).ok_or(MISSING)?;
        if ids.next().is_some() {
            return Err(MISSING);
        }
        nodes.push(id.to_owned());
    }
    let files: HashSet<_> = nodes
        .iter()
        .map(|id| id.split("::").next().unwrap())
        .collect();
    let mut ids: HashSet<_> = nodes.iter().map(String::as_str).collect();
    if collected.len() != count
        || ids.len() != count
        || files != test_files.iter().map(String::as_str).collect()
        || !collected.iter().all(|id| ids.remove(id.as_str()))
    {
        return Err(CHANGED);
    }
    Ok(nodes)
}

#[test]
fn junit_binds_cases_to_original_files() {
    let report = r#"<testsuite tests="1" failures="0" errors="0" skipped="0"><properties><property name="xcagi_development_cases" value='["a.py::test_ok"]'/></properties><testcase><properties><property name="xcagi_development_nodeid" value="a.py::test_ok"/></properties></testcase></testsuite>"#;
    let check = |xml: &str| junit(xml.as_bytes(), &["a.py".into()]);
    assert_eq!(check(report).unwrap(), ["a.py::test_ok"]);
    assert_eq!(
        check(&report.replace("</testcase>", "<skipped/></testcase>")),
        Err(FAILED)
    );
    assert_eq!(
        check(&report.replacen("test_ok", "test_other", 1)),
        Err(CHANGED)
    );
    assert_eq!(
        check(&report.replace("tests=\"1\"", "tests=\"2\"")),
        Err(TOTALS)
    );
    assert!(check(&format!("<!DOCTYPE testsuite [<!ENTITY x 'y'>]>{report}")).is_err());
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::employee::requested_employee;
    use crate::verification::{child, Row};
    use pyo3::{
        exceptions::PyValueError,
        intern,
        prelude::*,
        types::{PyDict, PyList, PyTuple},
    };
    type Value<'py> = Bound<'py, PyAny>;

    #[pyfunction]
    fn development_junit(xml: &[u8], test_files: Vec<String>) -> PyResult<Vec<String>> {
        junit(xml, &test_files).map_err(PyValueError::new_err)
    }

    #[pyfunction]
    fn development_action(params: &Row<'_>, owner: &Value<'_>) -> PyResult<Action> {
        action(
            params.as_any(),
            requested_employee(params)?,
            |skill, employee| owner.call1((skill,))?.eq(employee),
            |tool| Ok(tool.str()?.into_any()),
        )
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
            let tool =
                if tool_id.eq(intern!(py, "employee"))? && action.eq(intern!(py, "execute"))? {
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
                } else if tool_id.eq(intern!(py, "super_employee"))?
                    && action.eq(intern!(py, "develop"))?
                {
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
                    let frozen =
                        child(&contract, "development")?.unwrap_or_else(|| PyDict::new(py));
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

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("DEVELOPMENT_ACTIONS", PyTuple::new(m.py(), TOOLS)?)?;
        m.add_function(wrap_pyfunction!(development_junit, m)?)?;
        m.add_function(wrap_pyfunction!(development_action, m)?)?;
        m.add_function(wrap_pyfunction!(development_rows, m)?)?;
        m.add_function(wrap_pyfunction!(development_deliveries, m)?)
    }
}
