//! Codex agent/status.rs leaves interrupted turns unresolved. Only the
//! original XCAGI child receipt can prove its files and business outcome.
use crate::verification::{
    child, flag, nonempty, text, verification_supports_business_completion, verified_surface,
};
use pyo3::types::{PyBool, PyDict, PyList, PySet, PyString};
use pyo3::{intern, prelude::*};
type Value<'py> = Bound<'py, PyAny>;
type Dict<'py> = Bound<'py, PyDict>;

#[pyfunction]
fn receipt_agreement<'py>(
    row: &Dict<'py>,
    receipt: &Dict<'py>,
    complete: bool,
) -> PyResult<Option<Value<'py>>> {
    let py = row.py();
    let state = dict_field!(row, "state");
    let status = dict_field!(receipt, "status");
    if !state.is_truthy()? || !status.is_truthy()? {
        return Ok(None);
    }
    if complete {
        if !dict_field!(receipt, "success").is(PyBool::new(row.py(), true)) {
            return Ok(None);
        }
        for (id, actual) in [
            (
                dict_field!(row, "child_run_id"),
                dict_field!(receipt, "run_id"),
            ),
            (
                dict_field!(row, "child_task_id"),
                dict_field!(receipt, "task_id"),
            ),
        ] {
            if !id.is_truthy()? || !actual.eq(id)? {
                return Ok(None);
            }
        }
    }
    let state = state.str()?.call_method0(intern!(py, "strip"))?;
    let pending = matches!(
        state.extract::<&str>(),
        Ok("" | "claimed" | "unknown" | "interrupted" | "partial" | "timed_out")
    );
    Ok((!pending && state.eq(status.str()?.call_method0(intern!(py, "strip"))?)?).then_some(state))
}

pub(crate) fn valid_id(id: &str) -> bool {
    let valid = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-');
    (1..=160).contains(&id.len()) && id.bytes().all(valid)
}

#[pyfunction]
fn verified_files<'py>(
    run: &Value<'py>,
    checked: &Bound<'py, PySet>,
    artifacts: &Value<'py>,
    key: &Bound<'py, PyString>,
    draft: Option<&Value<'py>>,
) -> PyResult<Vec<(Dict<'py>, Dict<'py>)>> {
    let py = run.py();
    let mut files = Vec::new();
    let run = run.extract::<&str>().unwrap_or_default();
    if !valid_id(run) || checked.is_empty() {
        return Ok(files);
    }
    for raw in artifacts.try_iter()? {
        let Ok(item) = raw?.cast_into::<PyDict>() else {
            continue;
        };
        let Ok(meta) = dict_field!(&item, "metadata").cast_into::<PyDict>() else {
            continue;
        };
        let kind = dict_field!(&item, "artifact_type");
        let id = dict_field!(&item, "artifact_id");
        let name = dict_field!(&item, "name");
        let sha = dict_field!(&meta, "sha256");
        if !matches!(kind.extract::<&str>(), Ok("file" | "office_document"))
            || !id.extract::<&str>().is_ok_and(valid_id)
            || !name.is_instance_of::<PyString>()
            || !name.call_method0(intern!(py, "strip"))?.is_truthy()?
            || !sha.extract::<&str>().is_ok_and(crate::digest_text)
        {
            continue;
        }
        let marker = meta
            .get_item(key)?
            .unwrap_or_else(|| py.None().into_bound(py));
        let (hash, publication) = if let Some(check) = draft {
            let proof = check.call1((marker,))?;
            if proof.is_none() {
                continue;
            }
            proof.extract::<(Value<'_>, Dict<'_>)>()?
        } else if marker.is_none() {
            (marker, PyDict::new(item.py()))
        } else {
            continue;
        };
        let uri = format!("/api/agent/runs/{run}/artifacts/{}", id.extract::<&str>()?);
        if checked.contains((&id, &sha, hash))? && dict_field!(&item, "uri").eq(&uri)? {
            files.push((item, publication));
        }
    }
    Ok(files)
}

#[pyfunction]
fn browser_observation_verified(report: &Value<'_>, output: &Value<'_>) -> PyResult<bool> {
    let (Ok(report), Ok(output)) = (report.cast::<PyDict>(), output.cast::<PyDict>()) else {
        return Ok(false);
    };
    let Ok(checks) = dict_field!(report, "checks").cast_into::<PyList>() else {
        return Ok(false);
    };
    if checks.len() != 1 {
        return Ok(false);
    }
    let Ok(check) = checks.get_item(0)?.cast_into::<PyDict>() else {
        return Ok(false);
    };
    let Some(evidence) = child(&check, "evidence")? else {
        return Ok(false);
    };
    let session = dict_field!(output, "session_id");
    Ok(
        verified_surface(report, &check, &evidence, "browser_session")?
            && text(&evidence, "verification_scope", "visible_page_observation")?
            && flag(&evidence, "current_state_verified", true)?
            && nonempty(output, &["session_id"])?
            && dict_field!(&evidence, "session_id").eq(session)?,
    )
}

// Host checks are lazy. Never read preview evidence after business or surface acceptance.
fn passed(checks: &Value<'_>) -> PyResult<bool> {
    if checks.is_none() {
        return Ok(false);
    }
    for check in checks.try_iter()? {
        if !check?.is_truthy()? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn receipt_disposition<'py>(
    status: &str,
    unknown: bool,
    verified: bool,
    control: bool,
    report: &Value<'py>,
    surfaces: &Value<'py>,
    previews: &Value<'py>,
) -> PyResult<(String, bool, Dict<'py>, &'static str)> {
    let reconcile = status == "completed" && unknown;
    let state = match status {
        "completed" if reconcile => "unknown",
        "completed" if !verified => "failed",
        other => other,
    };
    let fields = PyDict::new(report.py());

    let business = verified && !control && verification_supports_business_completion(report)?;
    let (scope, message) = if !verified {
        ("", "业务任务尚未完成")
    } else if business {
        ("business", "业务回执已核验")
    } else {
        if passed(surfaces)? {
            (
                "visible_page_assertion",
                "原页面操作已满足冻结验收条件，外部业务效果尚未独立核验",
            )
        } else if passed(previews)? {
            ("preview_only", "原原生预演已核验，外部业务效果尚未独立核验")
        } else {
            ("", "原执行回执已核验，业务目标尚未独立核验")
        }
    };
    let accepted = !scope.is_empty();
    fields.set_item("success", (accepted || control) && !reconcile)?;
    fields.set_item("verified", accepted && !reconcile)?;
    fields.set_item("contract_checked", verified)?;
    if verified && !business {
        fields.set_item("execution_receipt_verified", true)?;
        fields.set_item("business_effect_verified", false)?;
        if accepted {
            fields.set_item("verification_scope", scope)?;
        }
    }
    Ok((state.into(), reconcile, fields, message))
}

// Alias creation checks exact types. The later CAS compares values, as the
// original store does, against the same set of immutable call fields.
#[pyfunction]
fn receipt_identity_matches(
    current: &Dict<'_>,
    original: &Dict<'_>,
    strict: bool,
) -> PyResult<bool> {
    macro_rules! compare {
        ($($key:literal),*) => {$({
            let a = dict_field!(current, $key);
            let b = dict_field!(original, $key);
            if a.ne(&b)? || (strict && !a.get_type().is(b.get_type())) {
                return Ok(false);
            }
        })*};
    }
    compare!("child_task_id", "child_run_id", "fingerprint");
    compare!("tool_id", "action", "params", "generation");
    compare!(
        "goal_node_id",
        "hierarchy_plan_version",
        "hierarchy_parent_node_id"
    );
    compare!("narrowed_allowed_actions", "draft_scope", "context_keys");
    Ok(true)
}

/// Verify all attempts, including superseded effects, before projecting the latest.
/// Equal dicts are not interchangeable: a boolean and the number 1 compare equal.
#[pyfunction]
fn receipt_attempts<'py>(
    steps: &Value<'py>,
    calls: &Value<'py>,
    step_outputs: &Value<'py>,
) -> PyResult<Option<Dict<'py>>> {
    let py = calls.py();
    let envelopes = py.get_type::<crate::envelopes::ResultEnvelopes>();
    let latest = PyDict::new(py);
    let mut seen = std::collections::HashMap::new();
    for rows in [steps, calls] {
        for item in rows.try_iter()? {
            let item = item?;
            let output = item.getattr(intern!(py, "output"))?;
            // Keep the object alive while using its address for this observation.
            if seen.insert(output.as_ptr(), output.clone()).is_none() {
                let rows = envelopes.call1((&output, step_outputs, true))?;
                if crate::outcomes::execution_outcome(&rows, false, true)?.2 {
                    return Ok(None);
                }
            }
            if rows.is(calls) {
                latest.set_item(item.getattr(intern!(py, "step_id"))?, item)?;
            }
        }
    }
    Ok(Some(latest))
}

#[pyfunction]
fn receipt_snapshot_matches(current: &Dict<'_>, original: &Dict<'_>) -> PyResult<bool> {
    for (id, call) in original {
        let row = current.as_any().get_item(id)?;
        if !receipt_identity_matches(row.cast()?, call.cast()?, false)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn child_call_projection<'py>(
    raw: &Dict<'py>,
    child_id: &Value<'py>,
    prior: Option<&Value<'py>>,
) -> PyResult<Option<Dict<'py>>> {
    let py = raw.py();
    let id = raw.as_any().get_item(intern!(py, "call_id"))?;
    if let Some(prior) = prior {
        let before = prior.getattr("status")?;
        before.hash()?;
        if !matches!(
            before.extract::<&str>(),
            Ok("pending" | "running" | "waiting_user")
        ) {
            return Ok(None);
        }
        let after = dict_field!(raw, "status");
        after.hash()?;
        if !matches!(
            after.extract::<&str>(),
            Ok("completed" | "failed" | "cancelled" | "blocked" | "unknown")
        ) {
            return Ok(None);
        }
        let meta = prior.getattr("metadata")?.cast_into::<PyDict>()?;
        if !text(&meta, "source", "xiaox_child_receipt")?
            || dict_field!(&meta, "child_run_id").ne(child_id)?
            || dict_field!(&meta, "child_call_id").ne(&id)?
        {
            return Ok(None);
        }
        for key in ["tool_id", "action", "step_id", "node_id"] {
            let next = raw
                .get_item(key)?
                .unwrap_or_else(|| py.None().into_bound(py));
            if prior.getattr(key)?.ne(next)? {
                return Ok(None);
            }
        }
    }
    // The original child owns verification. Only digest links enter the display copy.
    let mut meta = dict_field!(raw, "metadata");
    if !meta.is_truthy()? {
        meta = PyDict::new(py).into_any();
    }
    let public = PyDict::new(py);
    for item in meta.call_method0(intern!(py, "items"))?.try_iter()? {
        let (key, value) = item?.extract::<(Value<'_>, Value<'_>)>()?;
        let private = key.call_method1(intern!(py, "startswith"), ("verification",))?;
        if !private.is_truthy()? {
            public.set_item(key, value)?;
        }
    }
    let proof = PyDict::new(py);
    let get = intern!(py, "get");
    let digest = |name: &str, key: &str| -> PyResult<()> {
        let row = meta.call_method1(get, (name,))?;
        let value = if row.is_truthy()? {
            row.call_method1(get, (key,))?
        } else {
            py.None().into_bound(py)
        };
        proof.set_item(key, value)
    };
    digest("verification_contract", "contract_sha256")?;
    proof.set_item(
        "output_sha256",
        meta.call_method1(get, ("verification_output_sha256",))?,
    )?;
    digest("verification", "report_sha256")?;
    public.set_item("source", "xiaox_child_receipt")?;
    public.set_item("child_run_id", child_id)?;
    public.set_item("child_call_id", id)?;
    public.set_item("child_verification", proof)?;
    Ok(Some(public))
}

/// A later attempt cannot erase an unaccounted-for original write. The
/// host binds each frozen input, verifies any read artifacts and owns SQL.
#[pyfunction]
fn rejection_history(
    steps: &Dict<'_>,
    calls: &Dict<'_>,
    artifacts: &Value<'_>,
    settle: &Value<'_>,
    denied: &Value<'_>,
    accepted: &Value<'_>,
) -> PyResult<bool> {
    let py = calls.py();
    let attempted = PySet::empty(py)?;
    for (_, call) in calls {
        attempted.add(call.getattr(intern!(py, "step_id"))?)?
    }
    for (id, step) in steps {
        let state = step.getattr(intern!(py, "status"))?;
        state.hash()?;
        if matches!(state.extract::<&str>(), Ok("running" | "retrying"))
            || (!attempted.contains(id)?
                && (step.getattr("attempt_count")?.is_truthy()?
                    || step.getattr("started_at")?.is_truthy()?))
        {
            return Ok(false);
        }
    }
    let reads = PySet::empty(py)?;
    let mut safe = true;
    for (id, call) in calls {
        match settle.call1((call,))?.extract::<&str>()? {
            "read" => reads.add(id)?,
            "not_executed" => (),
            _ => safe = false,
        }
    }
    if !denied.call0()?.is_truthy()? || !safe {
        return Ok(false);
    }
    for artifact in artifacts.try_iter()? {
        let meta = artifact?.getattr("metadata")?;
        if !meta.is_truthy()? {
            return Ok(false);
        }
        let id = meta.call_method1("get", ("call_id",))?;
        if !id.is_instance_of::<PyString>()
            || !reads.contains(&id)?
            || !accepted
                .call1((calls.as_any().get_item(id)?,))?
                .is_truthy()?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn child_completion(
    metadata: &Dict<'_>,
    steps: &Value<'_>,
    compensations: &Value<'_>,
    planned: &Value<'_>,
) -> PyResult<bool> {
    if !passed(steps)?
        || !passed(compensations)?
        || dict_field!(metadata, "compensation_pending_node_ids").is_truthy()?
    {
        return Ok(false);
    }
    let ids = PySet::empty(metadata.py())?;
    for step in planned.try_iter()? {
        ids.add(step?.getattr("node_id")?)?;
    }
    let undone = dict_field!(metadata, "compensated_node_ids");
    Ok(!undone.is_truthy()? || !ids.call_method1("intersection", (undone,))?.is_truthy()?)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(receipt_attempts, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_snapshot_matches, m)?)?;
    m.add_function(wrap_pyfunction!(rejection_history, m)?)?;
    m.add_function(wrap_pyfunction!(child_completion, m)?)?;
    m.add_function(wrap_pyfunction!(child_call_projection, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_identity_matches, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_disposition, m)?)?;
    m.add_function(wrap_pyfunction!(browser_observation_verified, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_agreement, m)?)?;
    m.add_function(wrap_pyfunction!(verified_files, m)?)
}
