//! Reduce verified observations only. Reading, authorizing and rereading the
//! original SQL sources belongs to the host, never to the derived manifest.
use crate::{context::View, outcomes::Receipt};
use indexmap::IndexMap;
use std::collections::{BTreeSet, HashMap, HashSet};

pub(crate) fn valid_id(id: &str) -> bool {
    let valid = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-');
    (1..=160).contains(&id.len()) && id.bytes().all(valid)
}

#[derive(Default)]
pub struct ArtifactVersions(IndexMap<String, (String, bool, HashSet<String>)>);
impl ArtifactVersions {
    pub fn observe(&mut self, owner: &str, uri: String, digest: String) {
        let entry = self
            .0
            .entry(uri)
            .or_insert_with(|| (digest.clone(), false, HashSet::new()));
        entry.1 |= entry.0 != digest;
        entry.2.insert(owner.to_owned());
    }
    pub fn conflicts(self) -> impl Iterator<Item = (String, HashSet<String>)> {
        self.0
            .into_iter()
            .filter_map(|(uri, (_, different, owners))| different.then_some((uri, owners)))
    }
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
pub type Summary = (bool, &'static str, Vec<String>, Vec<String>);

/// Seed conflicts before visiting sources. Keep declaration order for reads,
/// but emit affected and preserved IDs in deterministic order.
#[derive(Default)]
pub struct Manifest {
    ids: BTreeSet<String>,
    affected: BTreeSet<String>,
    dependents: Edges,
    conflicted: bool,
    invalid: bool,
    rank: Option<usize>,
}
impl Manifest {
    pub fn conflict(&mut self, code: Option<&str>) {
        self.conflicted = true;
        self.invalid |= code != Some("result_not_settled");
    }
    pub fn affect(&mut self, id: String) {
        if !id.is_empty() {
            self.affected.insert(id);
        }
    }
    pub fn source<E>(
        &mut self,
        id: String,
        state: &str,
        dependencies: impl FnOnce(&mut dyn FnMut(String)) -> Result<(), E>,
    ) -> Result<(), E> {
        if let Some(rank) = PRIORITY.iter().position(|&s| s == state) {
            self.rank = Some(self.rank.map_or(rank, |prev| prev.min(rank)));
        }
        if !self.affected.is_empty() {
            dependencies(&mut |dependency| {
                self.dependents
                    .entry(dependency)
                    .or_default()
                    .push(id.clone())
            })?;
        }
        self.ids.insert(id);
        Ok(())
    }
    pub fn finish(mut self) -> Summary {
        propagate(self.dependents, &mut self.affected);
        let complete = !self.ids.is_empty() && !self.conflicted;
        let fallback = if complete { "completed" } else { "blocked" };
        let state = if self.invalid {
            "unknown"
        } else {
            self.rank.map_or(fallback, |i| PRIORITY[i])
        };
        let preserved = self.ids.difference(&self.affected).cloned().collect();
        (
            complete,
            state,
            self.affected.into_iter().collect(),
            preserved,
        )
    }
}

pub fn artifact_owner(uri: &str) -> Option<&str> {
    let (owner, artifact) = uri
        .strip_prefix("/api/agent/runs/")?
        .split_once("/artifacts/")?;
    [owner, artifact].into_iter().all(valid_id).then_some(owner)
}

pub fn dependencies<R: View>(mut stack: Vec<R>, identity: impl Fn(&R) -> usize) -> Vec<String> {
    let mut ids = BTreeSet::new();
    let mut visited = HashSet::new();
    while let Some(value) = stack.pop() {
        if let Some(s) = value.string() {
            if let Some(id) = artifact_owner(s) {
                ids.insert(id.to_owned());
            }
        } else if visited.insert(identity(&value)) {
            value.push_children(&mut stack);
        }
    }
    ids.into_iter().collect()
}

pub fn manual<R: View>(metadata: &R) -> Result<bool, R::Error> {
    Ok(metadata.field("recovery")?.field("state")?.string()
        == Some("manual_reconciliation_required"))
}

pub fn clarification<R: crate::plan::Record>(
    steps: impl IntoIterator<Item = Result<R, R::Error>>,
) -> Result<bool, R::Error> {
    for step in steps {
        let step = step?;
        if crate::plan::required!(step, "status").equals("waiting_user")? {
            return crate::plan::required!(step, "tool_id").equals("clarify");
        }
    }
    Ok(true)
}

/// A reply is not proof of a business effect. Inspect the actual envelopes
/// only after all three host reply flags have been established.
pub fn child_state<R: Receipt>(
    state: &str,
    manual: impl FnOnce() -> Result<bool, R::Error>,
    status: impl FnOnce() -> Result<String, R::Error>,
    clarify: impl FnOnce() -> Result<bool, R::Error>,
    output: impl FnOnce() -> Result<R, R::Error>,
    unknown: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<String, R::Error> {
    if state == "unknown" || manual()? {
        return Ok("unknown".into());
    }
    let status = status()?;
    if matches!(status.as_str(), "cancelled" | "rejected" | "paused") {
        return Ok(status);
    }
    if state == "waiting_user" {
        return Ok(if clarify()? {
            "waiting_input"
        } else {
            "waiting_approval"
        }
        .into());
    }
    if status == "completed" {
        let reply = output()?.field("xiaox_result")?;
        if reply.yes("ok")?
            && reply.yes("reply_completed")?
            && reply.field("execution_state")?.string() == Some("completed")
            && !unknown()?
        {
            return Ok(status);
        }
    }
    Ok(state.into())
}

pub fn report_checks<R: Receipt>(
    step: &R,
    verified: bool,
    protocol: Option<&str>,
) -> Result<Option<R>, R::Error> {
    if verified && !(step.field("status")?.string() == Some("verified") && step.yes("accepted")?) {
        return Ok(None);
    }
    if let Some(name) = protocol {
        if let Some(value) = step.get("protocol")? {
            if value.string() != Some(name) {
                return Ok(None);
            }
        }
    }
    let Some(checks) = step.get("checks")? else {
        return Ok(None);
    };
    if protocol.is_some() && !checks.truthy()? {
        return Ok(None);
    }
    Ok(Some(checks))
}

pub type Proof<R> = (R, R, Option<R>);
pub fn proof<R: View>(
    row: &R,
    scope: Option<&R>,
    publication: bool,
) -> Result<Option<Proof<R>>, R::Error> {
    if row.field("source")?.string() != Some("run_artifact")
        || row.field("status")?.string() != Some("passed")
    {
        return Ok(None);
    }
    let Some(proof) = row.get("evidence")?.filter(View::is_object) else {
        return Ok(None);
    };
    if let Some(run_id) = scope {
        if !proof.field("run_id")?.same(run_id)? {
            return Ok(None);
        }
    }
    let id = proof.field("artifact_id")?;
    let hash = proof.field("sha256")?;
    if !id.is_string() || !hash.is_string() {
        return Ok(None);
    }
    let draft = if publication {
        proof.get("draft_sha256")?
    } else {
        None
    };
    if draft.as_ref().is_some_and(|d| !d.is_string()) {
        return Ok(None);
    }
    Ok(Some((id, hash, draft)))
}

// Registered links precede runtime calls. Retries never move an earlier ID.
fn links<R: View>(metadata: &R) -> Result<[(bool, R); 2], R::Error> {
    Ok([
        (true, metadata.field("child_results")?),
        (false, metadata.field("xiaox_runtime")?.field("calls")?),
    ])
}

pub fn registered(metadata: &serde_json::Value) -> indexmap::IndexSet<&str> {
    let mut result = indexmap::IndexSet::new();
    for (direct, rows) in links(&metadata).unwrap() {
        if let Some(rows) = rows.as_object() {
            for (key, row) in rows {
                let id = if direct {
                    Some(key.as_str())
                } else {
                    row.get("child_run_id").and_then(serde_json::Value::as_str)
                };
                if let Some(id) = id.filter(|id| !id.is_empty()) {
                    result.insert(id);
                }
            }
        }
    }
    result
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{ArtifactVersions, Manifest, Summary};
    use crate::verification::Row;
    use pyo3::{
        prelude::*,
        types::{PyDict, PyList, PySet, PyString},
    };
    #[pyfunction]
    fn artifact_conflict_owners<'py>(sources: &Bound<'py, PyAny>) -> PyResult<Row<'py>> {
        let mut versions = ArtifactVersions::default();
        for pair in sources.try_iter()? {
            let (owner, rows): (String, Bound<'_, PyAny>) = pair?.extract()?;
            for artifact in rows.try_iter()? {
                let artifact = artifact?;
                versions.observe(
                    &owner,
                    artifact.get_item("uri")?.extract()?,
                    artifact.get_item("sha256")?.extract()?,
                );
            }
        }
        use pyo3::types::IntoPyDict;
        versions.conflicts().into_py_dict(sources.py())
    }

    #[pyfunction]
    fn manifest_outcome(sources: &Row<'_>, conflicts: &Bound<'_, PyList>) -> PyResult<Summary> {
        let mut manifest = Manifest::default();
        for conflict in conflicts.iter() {
            manifest.conflict(
                dict_field!(conflict.cast::<PyDict>()?, "code")
                    .extract::<&str>()
                    .ok(),
            );
            for id in conflict.get_item("run_ids")?.try_iter()? {
                manifest.affect(id?.extract()?);
            }
        }
        for (id, source) in sources.iter() {
            let id = id.extract()?;
            let state = source.get_item("execution_status")?;
            manifest.source(id, state.extract()?, |add| -> PyResult<()> {
                for key in ["children", "dependencies"] {
                    for dep in source.get_item(key)?.try_iter()? {
                        add(dep?.extract()?)
                    }
                }
                Ok(())
            })?;
        }
        Ok(manifest.finish())
    }

    #[pyfunction]
    fn artifact_dependencies(parameters: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
        Ok(super::dependencies(
            parameters.try_iter()?.collect::<PyResult<_>>()?,
            |v| v.as_ptr() as usize,
        ))
    }
    #[pyfunction]
    fn manual_reconciliation(run: &Bound<'_, PyAny>) -> PyResult<bool> {
        super::manual(run.getattr("metadata")?.cast::<PyDict>()?.as_any())
    }
    #[pyfunction]
    fn clarification_wait(run: &Bound<'_, PyAny>) -> PyResult<bool> {
        super::clarification(run.getattr("steps")?.try_iter()?)
    }
    #[pyfunction]
    fn child_execution_state(
        child_run: &Bound<'_, PyAny>,
        state: &str,
        envelopes: &Bound<'_, PyAny>,
    ) -> PyResult<String> {
        super::child_state(
            state,
            || manual_reconciliation(child_run),
            || child_run.getattr("status")?.extract(),
            || clarification_wait(child_run),
            || child_run.getattr("final_output"),
            || Ok(crate::outcomes::execution_outcome(envelopes, false, true)?.2),
        )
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
            let Ok(_) = report.cast::<PyDict>() else {
                if protocol.is_some() {
                    continue;
                }
                return Err(pyo3::exceptions::PyTypeError::new_err(
                    "invalid verification step",
                ));
            };
            if let Some(checks) = super::report_checks(&report, verified, protocol)? {
                collect_checks(&keys, &checks, Some(run_id), protocol)?;
            }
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

    fn collect_checks<'py>(
        keys: &Bound<'_, PySet>,
        checks: &Bound<'py, PyAny>,
        scope: Option<&Bound<'py, PyAny>>,
        protocol: Option<&str>,
    ) -> PyResult<()> {
        for check in checks.try_iter()? {
            let check = check?;
            let Ok(_) = check.cast::<PyDict>() else {
                if protocol.is_some() || scope.is_none() {
                    continue;
                }
                return Err(pyo3::exceptions::PyTypeError::new_err(
                    "invalid artifact check",
                ));
            };
            if let Some((id, hash, draft)) = super::proof(&check, scope, protocol.is_some())? {
                if protocol.is_some() {
                    keys.add((id, hash, draft))?;
                } else {
                    keys.add((id, hash))?;
                }
            }
        }
        Ok(())
    }
    #[pyfunction]
    fn registered_children<'py>(metadata: &Row<'py>) -> PyResult<Bound<'py, PyList>> {
        let result = PyDict::new(metadata.py());
        for (direct, rows) in super::links(metadata.as_any())? {
            let Ok(rows) = rows.cast::<PyDict>() else {
                continue;
            };
            for (key, row) in rows.iter() {
                let id = if direct {
                    key
                } else {
                    crate::context::View::field(&row, "child_run_id")?
                };
                if id.is_instance_of::<PyString>() && id.is_truthy()? {
                    result.set_item(id, ())?;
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

#[test]
fn foreign_proof_and_unsettled_parent_cannot_pass() {
    use serde_json::json;
    let check = json!({"source":"run_artifact","status":"passed","evidence":{"run_id":"other","artifact_id":"x","sha256":"y"}});
    assert!(proof(&&check, Some(&&json!("owner")), false)
        .unwrap()
        .is_none());
    let links = json!({"child_results":{"first":{}}, "xiaox_runtime":{"calls":{"a":{"child_run_id":"next"},"b":{"child_run_id":"first"}}}});
    assert_eq!(
        registered(&links).into_iter().collect::<Vec<_>>(),
        ["first", "next"]
    );
    let mut m = Manifest::default();
    m.conflict(Some("result_not_settled"));
    m.affect("missing".into());
    m.source("parent".into(), "completed", |add| {
        add("missing".into());
        Ok::<_, ()>(())
    })
    .unwrap();
    let (complete, state, affected, _) = m.finish();
    assert!(!complete && state == "blocked");
    assert_eq!(affected, ["missing", "parent"]);
}
