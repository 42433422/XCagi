//! Reduce verified observations only. Reading, authorizing and rereading the
//! original SQL sources belongs to the host, never to the derived manifest.
use crate::verification::{child, flag, text, Row};
use indexmap::IndexMap;
use pyo3::{
    prelude::*,
    types::{PyDict, PyList, PySet, PyString},
};
use std::collections::{BTreeSet, HashMap, HashSet};

#[pyfunction]
fn artifact_conflict_owners<'py>(sources: &Bound<'py, PyAny>) -> PyResult<Row<'py>> {
    let mut versions = IndexMap::<String, (String, bool, HashSet<String>)>::new();
    for pair in sources.try_iter()? {
        let (owner, rows): (String, Bound<'_, PyAny>) = pair?.extract()?;
        for artifact in rows.try_iter()? {
            let artifact = artifact?;
            let uri = artifact.get_item("uri")?.extract()?;
            let digest: String = artifact.get_item("sha256")?.extract()?;
            let entry = versions
                .entry(uri)
                .or_insert_with(|| (digest.clone(), false, HashSet::new()));
            entry.1 |= entry.0 != digest;
            entry.2.insert(owner.clone());
        }
    }
    let result = PyDict::new(sources.py());
    for (uri, (_, different, owners)) in versions {
        if different {
            result.set_item(uri, owners)?;
        }
    }
    Ok(result)
}

// Like Codex live_thread_spawn_descendants, consume adjacency lists once.
// Here invalidation travels *up* the parent and artifact-consumer edges.
// Missing descendants can seed the walk even if they have no source row.
pub(crate) type Edges = HashMap<String, Vec<String>>;
pub(crate) fn propagate(mut dependents: Edges, affected: &mut BTreeSet<String>) {
    let mut stack: Vec<_> = affected.iter().cloned().collect();
    while let Some(id) = stack.pop() {
        if let Some(parents) = dependents.remove(&id) {
            for parent in parents {
                if affected.insert(parent.clone()) {
                    stack.push(parent);
                }
            }
        }
    }
}

const PRIORITY: [&str; 13] = [
    "unknown",
    "cancelled",
    "rejected",
    "failed",
    "blocked",
    "waiting_approval",
    "waiting_input",
    "waiting_auth",
    "paused",
    "running",
    "queued",
    "planning",
    "retrying",
];
type Summary = (bool, &'static str, Vec<String>, Vec<String>);

#[pyfunction]
fn manifest_outcome(sources: &Row<'_>, conflicts: &Bound<'_, PyList>) -> PyResult<Summary> {
    let mut affected = BTreeSet::new();
    let mut invalid = false;
    for conflict in conflicts.iter() {
        invalid |= !text(conflict.cast()?, "code", "result_not_settled")?;
        for id in conflict.get_item("run_ids")?.try_iter()? {
            let id: String = id?.extract()?;
            if !id.is_empty() {
                affected.insert(id);
            }
        }
    }
    let mut priority = PRIORITY.len();
    let mut dependents = Edges::new();
    let mut ids = BTreeSet::new();
    for (id, source) in sources.iter() {
        let id: String = id.extract()?;
        let state = source.get_item("execution_status")?;
        let state = state.extract::<&str>()?;
        if let Some(rank) = PRIORITY.iter().position(|&s| s == state) {
            priority = priority.min(rank);
        }
        if !affected.is_empty() {
            for key in ["children", "dependencies"] {
                for dependency in source.get_item(key)?.try_iter()? {
                    dependents
                        .entry(dependency?.extract()?)
                        .or_default()
                        .push(id.clone());
                }
            }
        }
        ids.insert(id);
    }
    propagate(dependents, &mut affected);
    let complete = !ids.is_empty() && conflicts.is_empty();
    let fallback = if complete { "completed" } else { "blocked" };
    let state = if invalid {
        "unknown"
    } else {
        PRIORITY.get(priority).copied().unwrap_or(fallback)
    };
    let preserved = ids.difference(&affected).cloned().collect();
    Ok((complete, state, affected.into_iter().collect(), preserved))
}

fn artifact_owner(uri: &str) -> Option<&str> {
    let (owner, artifact) = uri
        .strip_prefix("/api/agent/runs/")?
        .split_once("/artifacts/")?;
    [owner, artifact]
        .into_iter()
        .all(crate::runtime_receipts::valid_id)
        .then_some(owner)
}

#[pyfunction]
fn artifact_dependencies(parameters: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let mut ids = BTreeSet::new();
    let mut stack = parameters.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    let mut visited = HashSet::new();
    while let Some(value) = stack.pop() {
        if let Ok(s) = value.cast::<PyString>() {
            if let Some(id) = artifact_owner(&s.to_string_lossy()) {
                ids.insert(id.to_owned());
            }
        } else if visited.insert(value.as_ptr()) {
            if let Ok(row) = value.cast::<PyDict>() {
                stack.extend(row.iter().map(|(_, v)| v));
            } else if let Ok(items) = value.cast::<PyList>() {
                stack.extend(items.iter());
            }
        }
    }
    Ok(ids.into_iter().collect())
}

#[pyfunction]
fn manual_reconciliation(run: &Bound<'_, PyAny>) -> PyResult<bool> {
    let metadata = run.getattr("metadata")?;
    match child(metadata.cast()?, "recovery")? {
        Some(row) => text(&row, "state", "manual_reconciliation_required"),
        None => Ok(false),
    }
}

#[pyfunction]
fn clarification_wait(run: &Bound<'_, PyAny>) -> PyResult<bool> {
    for step in run.getattr("steps")?.try_iter()? {
        let step = step?;
        if step.getattr("status")?.eq("waiting_user")? {
            return step.getattr("tool_id")?.eq("clarify");
        }
    }
    Ok(true)
}

#[pyfunction]
fn child_execution_state(
    child_run: &Bound<'_, PyAny>,
    state: &str,
    envelopes: &Bound<'_, PyAny>,
) -> PyResult<String> {
    if state == "unknown" || manual_reconciliation(child_run)? {
        return Ok("unknown".into());
    }
    let status: String = child_run.getattr("status")?.extract()?;
    if matches!(status.as_str(), "cancelled" | "rejected" | "paused") {
        return Ok(status);
    }
    if state == "waiting_user" {
        return Ok(if clarification_wait(child_run)? {
            "waiting_input"
        } else {
            "waiting_approval"
        }
        .into());
    }
    // Reply-only completion never proves a successful business write.
    if status == "completed" {
        let output = child_run.getattr("final_output")?;
        if let Ok(row) = output.cast::<PyDict>() {
            if let Some(reply) = child(row, "xiaox_result")? {
                if flag(&reply, "ok", true)?
                    && flag(&reply, "reply_completed", true)?
                    && text(&reply, "execution_state", "completed")?
                    && !crate::outcomes::execution_outcome(envelopes, false, true)?.2
                {
                    return Ok(status);
                }
            }
        }
    }
    Ok(state.into())
}

/// Reports are inspected once per observation. A manifest requires a matching
/// run, a fresh delivery also requires an accepted step, and a publication
/// binds the optional draft digest under the original receipt protocol.
#[pyfunction(signature=(reports, run_id, *, verified=false, protocol=None))]
fn artifact_proofs<'py>(
    reports: &Bound<'py, PyAny>,
    run_id: &Bound<'py, PyAny>,
    verified: bool,
    protocol: Option<&str>,
) -> PyResult<Bound<'py, PySet>> {
    let keys = PySet::empty(reports.py())?;
    for report in reports.try_iter()? {
        let report = report?;
        let Ok(step) = report.cast::<PyDict>() else {
            if protocol.is_some() {
                continue;
            }
            return Err(pyo3::exceptions::PyTypeError::new_err(
                "invalid verification step",
            ));
        };
        if verified && !(text(step, "status", "verified")? && flag(step, "accepted", true)?) {
            continue;
        }
        if let Some(name) = protocol {
            if step.contains("protocol")? && !text(step, "protocol", name)? {
                continue;
            }
        }
        let Some(checks) = step.get_item("checks")? else {
            continue;
        };
        if protocol.is_some() && !checks.is_truthy()? {
            continue;
        }
        collect_checks(&keys, &checks, Some(run_id), protocol)?;
    }
    Ok(keys)
}

// Checks already bound by the host to an individual original tool call.
#[pyfunction]
fn artifact_check_keys<'py>(checks: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PySet>> {
    let keys = PySet::empty(checks.py())?;
    collect_checks(&keys, checks, None, None)?;
    Ok(keys)
}

fn collect_checks(
    keys: &Bound<'_, PySet>,
    checks: &Bound<'_, PyAny>,
    scope: Option<&Bound<'_, PyAny>>,
    protocol: Option<&str>,
) -> PyResult<()> {
    for check in checks.try_iter()? {
        let check = check?;
        let Ok(row) = check.cast::<PyDict>() else {
            if protocol.is_some() || scope.is_none() {
                continue;
            }
            return Err(pyo3::exceptions::PyTypeError::new_err(
                "invalid artifact check",
            ));
        };
        if !text(row, "source", "run_artifact")? || !text(row, "status", "passed")? {
            continue;
        }
        let Some(proof) = child(row, "evidence")? else {
            continue;
        };
        if let Some(run_id) = scope {
            if !dict_field!(&proof, "run_id").eq(run_id)? {
                continue;
            }
        }
        let id = dict_field!(&proof, "artifact_id");
        let hash = dict_field!(&proof, "sha256");
        if protocol.is_some() {
            let draft = dict_field!(&proof, "draft_sha256");
            if id.is_instance_of::<PyString>()
                && hash.is_instance_of::<PyString>()
                && (!proof.contains("draft_sha256")? || draft.is_instance_of::<PyString>())
            {
                keys.add((id, hash, draft))?;
            }
        } else if id.is_instance_of::<PyString>() && hash.is_instance_of::<PyString>() {
            keys.add((id, hash))?;
        }
    }
    Ok(())
}

#[pyfunction]
fn registered_children<'py>(metadata: &Row<'py>) -> PyResult<Bound<'py, PyList>> {
    // Registration order is observable. Keep the first occurrence across
    // durable links and runtime calls, even when the latter are retries.
    let result = PyDict::new(metadata.py());
    if let Some(rows) = child(metadata, "child_results")? {
        for (id, _) in rows.iter() {
            if id.is_instance_of::<PyString>() && id.is_truthy()? {
                result.set_item(id, ())?
            }
        }
    }
    if let Some(runtime) = child(metadata, "xiaox_runtime")? {
        if let Some(calls) = child(&runtime, "calls")? {
            for (_, raw) in calls.iter() {
                if let Ok(call) = raw.cast::<PyDict>() {
                    let id = dict_field!(call, "child_run_id");
                    if id.is_instance_of::<PyString>() && id.is_truthy()? {
                        result.set_item(id, ())?
                    }
                }
            }
        }
    }
    Ok(result.keys())
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(artifact_check_keys, m)?)?;
    m.add_function(wrap_pyfunction!(artifact_proofs, m)?)?;
    m.add_function(wrap_pyfunction!(registered_children, m)?)?;
    m.add_function(wrap_pyfunction!(artifact_conflict_owners, m)?)?;
    m.add_function(wrap_pyfunction!(artifact_dependencies, m)?)?;
    m.add_function(wrap_pyfunction!(manifest_outcome, m)?)?;
    m.add_function(wrap_pyfunction!(manual_reconciliation, m)?)?;
    m.add_function(wrap_pyfunction!(clarification_wait, m)?)?;
    m.add_function(wrap_pyfunction!(child_execution_state, m)?)
}

#[test]
fn invalidation_crosses_artifact_cycles_and_stops_before_siblings() {
    let mut affected = BTreeSet::from(["missing".into()]);
    let edges = Edges::from([
        ("missing".into(), vec!["a".into()]),
        ("a".into(), vec!["b".into()]),
        ("b".into(), vec!["a".into(), "parent".into()]),
        ("sibling".into(), vec!["parent".into()]),
    ]);
    propagate(edges, &mut affected);
    assert_eq!(
        affected.into_iter().collect::<Vec<_>>(),
        ["a", "b", "missing", "parent"]
    );
    assert_eq!(
        artifact_owner("/api/agent/runs/a_2/artifacts/t-1"),
        Some("a_2")
    );
    assert_eq!(artifact_owner("/api/agent/runs/a/artifacts/t/x"), None);
}
