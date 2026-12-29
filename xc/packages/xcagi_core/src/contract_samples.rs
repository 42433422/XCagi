//! Ordered planner examples are data, not executable tool calls. As in Codex
//! core/src/mcp_tool_approval_templates.rs, embed the reviewed JSON at build
//! time. Never consult user files or regenerate the catalog for each request.
use serde_json::{json, Value};

// One record per tool/action example. Preserve both action and variant order
// when presenting the existing host contract.
type Example = (&'static str, &'static str, &'static str, Value, Value);

pub fn catalog() -> Vec<(&'static str, &'static str, Vec<Value>)> {
    let rows: Vec<Example> = serde_json::from_str(include_str!("contract_samples.json"))
        .expect("invalid embedded action examples");
    let mut groups = indexmap::IndexMap::new();
    for (tool, action, name, input, output) in rows {
        groups
            .entry((tool, action))
            .or_insert_with(Vec::new)
            .push(json!({"name":name, "input":input, "output":output}));
    }
    groups
        .into_iter()
        .map(|((t, a), rows)| (t, a, rows))
        .collect()
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn contract_samples() -> &'static str {
    static WIRE: std::sync::LazyLock<String> = std::sync::LazyLock::new(|| {
        serde_json::to_string(&catalog()).expect("examples contain only JSON")
    });
    &WIRE
}

#[test]
fn ordered_examples_keep_their_identity_and_outcomes() {
    let mut identities = std::collections::HashMap::new();
    for (tool, action, cases) in catalog() {
        assert!(!cases.is_empty());
        for case in &cases {
            let keys = case.as_object().unwrap().keys().map(String::as_str);
            assert!(keys.eq(["name", "input", "output"]));
        }
        assert!(identities.insert((tool, action), cases).is_none());
    }
    let documents = &identities[&("generate_office_document", "execute")];
    assert_eq!(documents[0]["name"], "generate_contract_docx");
    assert_eq!(documents[1]["name"], "generate_from_template");
    assert_eq!(
        identities[&("ocr", "request")][0]["output"]["success"],
        false
    );
}
#[cfg(feature = "python")]
mod examples {
    use pyo3::{
        intern,
        prelude::*,
        sync::PyOnceLock,
        types::{PyDict, PyList},
    };
    type Obj<'py> = Bound<'py, PyAny>;
    type Map<'py> = Bound<'py, PyDict>;

    fn kind(row: &Map<'_>) -> PyResult<String> {
        let t = dict_field!(row, "type");
        if !t.is_truthy()? {
            return Ok(String::new());
        }
        let s = t.str()?;
        Ok(s.to_str()?
            .trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
            .to_owned())
    }
    fn sample<'py>(key: &str, prop: &Map<'py>, depth: usize) -> PyResult<Obj<'py>> {
        if depth > 512 {
            return Err(pyo3::exceptions::PyRecursionError::new_err(
                "recursive contract schema",
            ));
        }
        let py = prop.py();
        for name in [intern!(py, "const"), intern!(py, "default")] {
            if let Some(v) = prop.get_item(name)? {
                static COPY: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
                let copy = COPY.import(py, "copy", "deepcopy")?;
                return copy.call1((v,));
            }
        }
        if let Ok(choices) = dict_field!(prop, "anyOf").cast_into::<PyList>() {
            if !choices.is_empty() {
                return sample(key, choices.get_item(0)?.cast()?, depth + 1);
            }
        }
        if let Ok(values) = dict_field!(prop, "enum").cast_into::<PyList>() {
            if !values.is_empty() {
                return values.get_item(0);
            }
        }
        let ty = kind(prop)?;
        let props = dict_field!(prop, "properties");
        let marker = || -> PyResult<Obj<'py>> {
            let d = PyDict::new(py);
            d.set_item("sample", true)?;
            Ok(d.into_any())
        };
        let one = |v: Obj<'py>| -> PyResult<Obj<'py>> { Ok(PyList::new(py, [v])?.into_any()) };
        match key {
            "success" => return Ok(true.into_pyobject(py)?.to_owned().into_any()),
            "ids" | "records" | "artifacts" | "data" if ty == "array" => return one(marker()?),
            "payload" if !props.is_truthy()? => return marker(),
            "created_customers" | "created_products" | "imported_count" => {
                return Ok(1i32.into_pyobject(py)?.into_any())
            }
            "download_url" => return Ok("/api/sample/download".into_pyobject(py)?.into_any()),
            "file_name" => return Ok("sample.docx".into_pyobject(py)?.into_any()),
            _ => (),
        }
        match ty.as_str() {
            "object" if props.is_truthy()? => Ok(payload(prop, depth + 1)?.into_any()),
            "object" => {
                let Ok(extra) = dict_field!(prop, "additionalProperties").cast_into::<PyDict>()
                else {
                    return marker();
                };
                let d = PyDict::new(py);
                d.set_item("sample", sample("sample", &extra, depth + 1)?)?;
                Ok(d.into_any())
            }
            "array" => {
                if let Ok(items) = dict_field!(prop, "items").cast_into::<PyDict>() {
                    if kind(&items)? == "string" {
                        return one(sample(key, &items, depth + 1)?);
                    }
                    if dict_field!(&items, "properties").is_truthy()? {
                        return one(payload(&items, depth + 1)?.into_any());
                    }
                }
                one(marker()?)
            }
            "integer" => Ok(1i32.into_pyobject(py)?.into_any()),
            "number" => Ok(1.0f64.into_pyobject(py)?.into_any()),
            "boolean" => Ok(true.into_pyobject(py)?.to_owned().into_any()),
            _ => {
                let sample = format!("sample_{key}");
                let pattern = dict_field!(prop, "pattern");
                if pattern.is_instance_of::<pyo3::types::PyString>() {
                    // Dynamic Mod contracts may use Python-specific pattern constructs.
                    static SEARCH: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
                    let search = SEARCH.import(py, "re", "search")?;
                    if search.call1((&pattern, &sample))?.is_none() {
                        static SHA256: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
                        let digest = SHA256
                            .import(py, "hashlib", "sha256")?
                            .call1((pyo3::types::PyBytes::new(py, sample.as_bytes()),))?
                            .call_method0("hexdigest")?;
                        if search.call1((pattern, &digest))?.is_truthy()? {
                            return Ok(digest);
                        }
                    }
                }
                Ok(sample.into_pyobject(py)?.into_any())
            }
        }
    }
    fn payload<'py>(schema: &Map<'py>, depth: usize) -> PyResult<Map<'py>> {
        let py = schema.py();
        let result = PyDict::new(py);
        if let Ok(props) = dict_field!(schema, "properties").cast_into::<PyDict>() {
            for (k, v) in props.iter() {
                let key = k.str()?;
                let prop = v.cast_into::<PyDict>().unwrap_or_else(|_| PyDict::new(py));
                result.set_item(&key, sample(key.to_str()?, &prop, depth)?)?;
            }
        }
        if let Ok(required) = dict_field!(schema, "required").cast_into::<PyList>() {
            for k in required.iter() {
                let key = k.str()?;
                if !result.contains(&key)? {
                    result.set_item(&key, format!("sample_{}", key.to_str()?))?;
                }
            }
        }
        Ok(result)
    }

    #[pyfunction]
    pub(crate) fn default_fixture<'py>(
        tool_id: &str,
        action: &str,
        input_schema: &Map<'py>,
        output_schema: &Map<'py>,
    ) -> PyResult<Vec<Map<'py>>> {
        let row = PyDict::new(input_schema.py());
        row.set_item("name", format!("{tool_id}.{action}.contract"))?;
        row.set_item("input", payload(input_schema, 0)?)?;
        row.set_item("output", payload(output_schema, 0)?)?;
        Ok(vec![row])
    }
}
#[cfg(feature = "python")]
pub(crate) use examples::default_fixture;
