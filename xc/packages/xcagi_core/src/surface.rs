//! Compare the independent observation with the host's frozen surface contract.
//! Keep normalization, canonical hashes, the clock and all I/O with the host.
use crate::verification::{flag, text, Row};
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList},
};

type Value<'py> = Bound<'py, PyAny>;

#[pyfunction]
fn surface_fresh(record: &Row<'_>, frozen: &Value<'_>, clock: &Value<'_>) -> PyResult<bool> {
    let at = dict_field!(record, "observed_at");
    Ok(
        (at.is_exact_instance_of::<PyInt>() || at.is_exact_instance_of::<PyFloat>())
            && frozen.le(&at)?
            && at.le(clock.call0()?.add(5)?)?,
    )
}

#[pyfunction]
fn surface_assertion(
    expected: &Row<'_>,
    actual: &Value<'_>,
    frozen: &Value<'_>,
    hash: &Value<'_>,
    normalize: &Value<'_>,
    clock: &Value<'_>,
) -> PyResult<bool> {
    let Ok(row) = actual.cast::<PyDict>() else {
        return Ok(false);
    };
    let kind = expected.as_any().get_item("kind")?;
    let digest = dict_field!(row, "expected_sha256");
    Ok(text(row, "status", "passed")?
        && dict_field!(row, "kind").eq(&kind)?
        && dict_field!(row, "assertion_sha256").eq(hash.call1((expected,))?)?
        && dict_field!(row, "observed_sha256").eq(&digest)?
        && digest.eq(hash.call1((normalize.call1((kind, dict_field!(expected, "expected")))?,))?)?
        && surface_fresh(row, frozen, clock)?)
}

#[pyfunction]
fn surface_steps(
    contract: &Row<'_>,
    receipt: &Row<'_>,
    frozen: &Value<'_>,
    hash: &Value<'_>,
    normalize: &Value<'_>,
    clock: &Value<'_>,
) -> PyResult<bool> {
    let matches = |plan: &Row<'_>, record: &Row<'_>, required: bool| -> PyResult<bool> {
        let checks = plan.as_any().get_item("assertions")?;
        let Ok(results) = dict_field!(record, "verification").cast_into::<PyList>() else {
            return Ok(false);
        };
        if (required && results.is_empty()) || checks.len()? != results.len() {
            return Ok(false);
        }
        for (check, result) in checks.try_iter()?.zip(results.iter()) {
            let check = check?.cast_into::<PyDict>()?;
            if !surface_assertion(&check, &result, frozen, hash, normalize, clock)? {
                return Ok(false);
            }
        }
        Ok(true)
    };
    let steps = contract.as_any().get_item("steps")?;
    let Ok(results) = dict_field!(receipt, "steps").cast_into::<PyList>() else {
        return Ok(false);
    };
    if !matches(contract, receipt, true)? || steps.len()? != results.len() {
        return Ok(false);
    }
    for (i, (step, result)) in steps.try_iter()?.zip(results.iter()).enumerate() {
        let expected = step?.cast_into::<PyDict>()?;
        let actual = result.cast::<PyDict>()?;
        if !dict_field!(actual, "index").eq(i)?
            || !dict_field!(actual, "action").eq(expected.as_any().get_item("action")?)?
            || !text(actual, "status", "completed")?
            || !matches(&expected, actual, false)?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn surface_attachment(contract: &Row<'_>, receipt: &Row<'_>) -> PyResult<bool> {
    let Ok(downloads) = dict_field!(receipt, "downloads").cast_into::<PyList>() else {
        return Ok(false);
    };
    let files = receipt.as_any().get_item("artifacts")?;
    if downloads.len() != 1 || files.len()? != 1 {
        return Ok(false);
    }
    let Ok(item) = downloads.get_item(0)?.cast_into::<PyDict>() else {
        return Ok(false);
    };
    let saved = files.get_item(0)?;
    let metadata = saved.get_item("metadata")?;
    Ok(
        dict_field!(receipt, "url").eq(contract.as_any().get_item("source_url")?)?
            && text(&item, "source", "direct_attachment")?
            && dict_field!(&item, "artifact_id").eq(saved.get_item("artifact_id")?)?
            && dict_field!(&item, "sha256").eq(metadata.get_item("sha256")?)?
            && dict_field!(&item, "size_bytes").eq(metadata.get_item("size_bytes")?)?,
    )
}

#[pyfunction]
fn screen_checks_match(observed: &Row<'_>, assertion: &Row<'_>, passed: bool) -> PyResult<bool> {
    let Ok(checks) = dict_field!(observed, "checks").cast_into::<PyList>() else {
        return Ok(false);
    };
    if checks.is_empty()
        || !flag(observed, "success", passed)?
        || !dict_field!(observed, "session_id").eq(assertion.as_any().get_item("session_id")?)?
        || !dict_field!(observed, "request_id").is_truthy()?
    {
        return Ok(false);
    }
    let mut results = checks.iter();
    let mut all = true;
    for (required, label) in [
        (
            dict_field!(assertion, "ref").is_truthy()?
                || dict_field!(assertion, "selector").is_truthy()?,
            "元素存在",
        ),
        (assertion.contains("value")?, "控件值"),
        (dict_field!(assertion, "text").is_truthy()?, "页面文本"),
        (dict_field!(assertion, "url_contains").is_truthy()?, "URL"),
    ] {
        if required {
            let Some(check) = results.next().and_then(|v| v.cast_into::<PyDict>().ok()) else {
                return Ok(false);
            };
            let ok = dict_field!(&check, "ok");
            if !ok.is_exact_instance_of::<PyBool>() || !text(&check, "check", label)? {
                return Ok(false);
            }
            all &= ok.is_truthy()?;
        }
    }
    Ok(results.next().is_none() && all == passed)
}

// Only the registered MCP envelope is covered, even when the DOM matches.
#[pyfunction]
fn surface_snapshot<'py>(
    output: &Row<'py>,
    observed: &Row<'py>,
    server: &str,
    frozen: &Value<'_>,
    clock: &Value<'_>,
    hash: &Value<'py>,
) -> PyResult<Option<(Value<'py>, Vec<&'static str>)>> {
    for (key, value) in [
        ("tool", "browser_snapshot"),
        ("result_type", "complete"),
        ("resultType", "complete"),
    ] {
        if output.contains(key)? && !text(output, key, value)? {
            return Ok(None);
        }
    }
    if !text(output, "server", server)?
        || (output.contains("observed_at")? && !surface_fresh(output, frozen, clock)?)
    {
        return Ok(None);
    }
    let claimed = output.copy()?;
    let actual = observed.copy()?;
    for row in [&claimed, &actual] {
        if row.contains("observed_at")? {
            row.del_item("observed_at")?
        }
    }
    let mut keys = Vec::new();
    for key in [
        "content",
        "content_blocks",
        "message",
        "resultType",
        "result_type",
        "server",
        "session_id",
        "structuredContent",
        "structured_content",
        "success",
        "tool",
    ] {
        if claimed.contains(key)? && actual.contains(key)? {
            keys.push(key)
        }
    }
    if keys.len() != claimed.len() || keys.len() != actual.len() {
        return Ok(None);
    }
    let digest = hash.call1((claimed,))?;
    Ok(digest.eq(hash.call1((actual,))?)?.then_some((digest, keys)))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(surface_fresh, m)?)?;
    m.add_function(wrap_pyfunction!(surface_assertion, m)?)?;
    m.add_function(wrap_pyfunction!(surface_steps, m)?)?;
    m.add_function(wrap_pyfunction!(surface_attachment, m)?)?;
    m.add_function(wrap_pyfunction!(screen_checks_match, m)?)?;
    m.add_function(wrap_pyfunction!(surface_snapshot, m)?)
}
