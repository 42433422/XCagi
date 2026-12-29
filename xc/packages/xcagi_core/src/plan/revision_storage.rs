//! Replay a complete selection prefix before admitting its next checkpoint.
//! Codex rollout_reconstruction retains only the surviving segment. XCAGI
//! also binds every prior selection digest and the original task budget.
use crate::{context::Meter, surface::Source};

pub const MAX_ROUNDS: usize = 4;
type Reason = &'static str;

/// Older receipts can be read without the publisher's schema and phase, but
/// their history digests must still describe the original unflattened prefix.
pub fn history_valid<V: Source + Meter>(
    record: &V,
    publish: bool,
    mut verify: impl FnMut(&V, &[V]) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    if !record.is_object() {
        return Ok(false);
    }
    let history = record.field("history")?;
    let entries: Vec<_> = match history.list() {
        Some(rows) if rows.len() < MAX_ROUNDS => rows.collect(),
        None if !publish && !history.truthy()? => Vec::new(),
        _ => return Ok(false),
    };
    if publish
        && (!record.field("schema")?.equals("plan_selection.v1")?
            || !matches!(
                record.field("phase")?.string(),
                Some("evaluating" | "evaluated")
            )
            || !record.field("round")?.integer())
    {
        return Ok(false);
    }
    for (index, row) in entries.iter().chain([record]).enumerate() {
        if !row.is_object()
            || (publish && !row.field("round")?.index(index + 1)?)
            || !verify(row, &entries[..index])?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

pub fn settle<V: Source + Meter>(
    before: &V,
    after: &V,
    fixed_policy_equal: impl FnOnce(&V, &V) -> Result<bool, V::Error>,
) -> Result<Option<Reason>, V::Error> {
    let pending = Some("selection may settle only its original pending round once");
    if !before.field("phase")?.equals("evaluating")? {
        return Ok(pending);
    }
    for key in [
        "decision_id",
        "round",
        "context_digest",
        "candidate_set_digest",
        "candidate_set",
        "plan_version",
        "created_at",
        "history",
    ] {
        if before.field(key)?.different(&after.field(key)?)? {
            return Ok(pending);
        }
    }
    let (old, new) = (before.field("policy")?, after.field("policy")?);
    let budget = Some("selection settlement cannot replace host policy or enlarge its budget");
    if !fixed_policy_equal(&old, &new)? {
        return Ok(budget);
    }
    for key in ["budget_units", "deadline_ms"] {
        let (Some(cap), Some(cost)) = (old.field(key)?.count(0)?, new.field(key)?.count(0)?) else {
            return Ok(budget);
        };
        if V::compare(&cost, &cap)?.is_gt() {
            return Ok(budget);
        }
    }
    let decision = after.field("decision")?;
    let selected = after.field("selected_candidate_id")?;
    let status = decision.field("status")?;
    let invalid = Some("selection result does not match its recorded decision");
    if decision
        .field("selected_candidate_id")?
        .different(&selected)?
    {
        return Ok(invalid);
    }
    let winner = match status.string() {
        Some("OPTIMAL" | "FEASIBLE") => true,
        Some("INFEASIBLE" | "UNKNOWN" | "MODEL_INVALID") => false,
        _ => return Ok(invalid),
    };
    Ok((winner != selected.truthy()?)
        .then_some("unknown or rejected selection cannot record a winner"))
}

#[cfg(feature = "python")]
pub(crate) use host::register;

#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::{context::View, dimensions::RunData, plan::attempt::version};
    use pyo3::{
        exceptions::PyValueError,
        prelude::*,
        types::{PyDict, PyInt, PyList},
    };
    type Obj<'py> = Bound<'py, PyAny>;

    fn checked_version<'py>(state: &Obj<'py>) -> PyResult<Obj<'py>> {
        version(state)?.ok_or_else(|| PyValueError::new_err("invalid plan revision version"))
    }

    #[pyfunction]
    fn revision_version<'py>(run: &Obj<'py>) -> PyResult<Obj<'py>> {
        checked_version(&run.attr("metadata")?.field("plan_revision")?)
    }

    #[pyfunction]
    fn selection_history_valid<'py>(
        record: &Obj<'py>,
        digest: &Obj<'py>,
        publish: bool,
    ) -> PyResult<bool> {
        history_valid(record, publish, |row, prefix| {
            let key = row.field("record_digest")?;
            if !key.is_truthy()? {
                return Ok(false);
            }
            let body = row.cast::<PyDict>()?.copy()?;
            body.del_item("record_digest")?;
            if !row.is(record) {
                body.set_item("history", PyList::new(row.py(), prefix)?)?;
            }
            key.eq(digest.call1((body,))?)
        })
    }

    // Evaluation and SQL publication must derive the same flat history.
    fn selection_prefix<'p>(previous: &Obj<'p>, append: bool) -> PyResult<Bound<'p, PyList>> {
        let prior = rows(previous, "history")?;
        let history = prior.get_slice(0, prior.len());
        if append && previous.truthy()? {
            let entry = previous.cast::<PyDict>()?.copy()?;
            if entry.contains("history")? {
                entry.del_item("history")?;
            }
            history.append(entry)?;
        }
        Ok(history)
    }

    // A matching pending checkpoint resumes without consuming another round.
    #[pyfunction]
    fn selection_round<'p>(
        previous: &Obj<'p>,
        context: &str,
        candidates: &str,
        matches_policy: &Obj<'p>,
    ) -> PyResult<(Reason, Obj<'p>, Bound<'p, PyList>)> {
        let py = previous.py();
        let same = previous.field("context_digest")?.eq(context)?
            && previous.field("candidate_set_digest")?.eq(candidates)?
            && matches_policy
                .call1((previous.get_item("policy")?,))?
                .is_truthy()?;
        let int = py.get_type::<PyInt>();
        if same && !previous.field("phase")?.eq("evaluating")? {
            return Ok(("replay", int.call0()?, PyList::empty(py)));
        }
        // Keep legacy int(...) coercion for reads. New SQL rows require strict integers.
        let prior = match previous.get("round")? {
            Some(v) => int.call1((v,))?,
            None => int.call0()?,
        };
        let round = prior.add(usize::from(!same))?;
        if round.gt(MAX_ROUNDS)? {
            return Ok(("exhausted", round, PyList::empty(py)));
        }
        Ok((
            if same { "resume" } else { "reserve" },
            round,
            selection_prefix(previous, !same)?,
        ))
    }

    fn reserve<'py>(
        run: &Obj<'py>,
        before: &Obj<'py>,
        after: &Obj<'py>,
        digest: &Obj<'py>,
    ) -> PyResult<bool> {
        let py = run.py();
        if after
            .get_item("history")?
            .ne(selection_prefix(before, true)?)?
        {
            return Ok(false);
        }
        let decision = after.field("decision")?;
        if !after.field("selected_candidate_id")?.is_none()
            || decision.cast::<PyDict>()?.len() != 3
            || !decision.field("status")?.eq("UNKNOWN")?
            || !decision.field("reason")?.eq("evaluation_in_progress")?
            || !decision.get_item("selected_candidate_id")?.is_none()
        {
            return Ok(false);
        }
        let frozen = PyDict::new(py);
        frozen.set_item("run_id", run.attr("run_id")?)?;
        for key in ["context_digest", "candidate_set_digest", "round", "policy"] {
            frozen.set_item(key, after.get_item(key)?)?;
        }
        after.field("decision_id")?.eq(digest.call1((frozen,))?)
    }

    fn fixed<'py>(policy: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
        let copy = policy.cast::<PyDict>()?.copy()?;
        for key in ["budget_units", "deadline_ms"] {
            if copy.contains(key)? {
                copy.del_item(key)?;
            }
        }
        Ok(copy)
    }

    #[pyfunction]
    fn selection_transition<'py>(
        run: &Obj<'py>,
        before: &Obj<'py>,
        after: &Obj<'py>,
        digest: &Obj<'py>,
        added: &Bound<'py, PyList>,
    ) -> PyResult<()> {
        if !selection_history_valid(after, digest, true)?
            || (!before.is_none() && !selection_history_valid(before, digest, true)?)
        {
            return Err(PyValueError::new_err(
                "selection record or original history digest changed",
            ));
        }
        if !after.field("activated_version")?.is_none()
            || after.field("plan_version")?.ne(revision_version(run)?)?
        {
            return Err(PyValueError::new_err(
                "selection activation requires original revision publication",
            ));
        }
        let candidates = after.get_item("candidate_set")?;
        if candidates
            .get_item("context_digest")?
            .ne(after.get_item("context_digest")?)?
            || digest
                .call1((candidates,))?
                .ne(after.get_item("candidate_set_digest")?)?
        {
            return Err(PyValueError::new_err(
                "selection candidate set does not match its frozen context",
            ));
        }
        if after.field("phase")?.eq("evaluating")? {
            if !reserve(run, before, after, digest)? {
                return Err(PyValueError::new_err(
                    "selection must reserve one next round with complete original history",
                ));
            }
        } else if let Some(problem) = settle(before, after, |a, b| fixed(a)?.eq(fixed(b)?))? {
            return Err(PyValueError::new_err(problem));
        }
        let missing = "selection evidence requires its original evaluation event";
        if added.len() != 1 {
            return Err(PyValueError::new_err(missing));
        }
        let event = added.get_item(0)?.attr("data")?;
        for key in [
            "decision_id",
            "candidate_set_digest",
            "selected_candidate_id",
            "status",
        ] {
            let expected = if key == "status" {
                after.get_item("decision")?.get_item(key)?
            } else {
                after.field(key)?
            };
            if event.field(key)?.ne(expected)? {
                return Err(PyValueError::new_err(missing));
            }
        }
        Ok(())
    }

    fn rows<'py>(record: &Obj<'py>, key: &'static str) -> PyResult<Bound<'py, PyList>> {
        let value = record.field(key)?;
        if value.truthy()? {
            Ok(value.cast_into::<PyList>()?)
        } else {
            Ok(PyList::empty(record.py()))
        }
    }

    #[pyfunction]
    fn revision_proposal<'py>(previous: &Obj<'py>, run: &Obj<'py>) -> PyResult<Obj<'py>> {
        let prior = previous.attr("metadata")?.field("plan_revision")?;
        let next = run.attr("metadata")?.field("plan_revision")?;
        let old = rows(&prior, "history")?;
        let new = rows(&next, "history")?;
        if checked_version(&next)?.ne(checked_version(&prior)?.add(1)?)?
            || new.len() != old.len() + 1
            || new.get_slice(0, old.len()).ne(&old)?
        {
            return Err(PyValueError::new_err(
                "plan history must append exactly one sequential revision",
            ));
        }
        new.get_item(old.len())?.field("proposal")
    }

    #[pyfunction]
    fn revision_reserved<'py>(
        previous: &Obj<'py>,
        base: &Obj<'py>,
        digest: &Obj<'py>,
    ) -> PyResult<()> {
        let prior = previous.attr("metadata")?.field("plan_revision")?;
        if !prior.field("attempts")?.any(|row| {
            Ok(row.field("base_version")?.eq(base)? && row.field("proposal_digest")?.eq(digest)?)
        })? {
            return Err(PyValueError::new_err(
                "plan revision requires its original durable attempt reservation",
            ));
        }
        Ok(())
    }

    // Only return a late source version or names to restore. Python owns
    // mutable models and applies the patch inside the existing SQL transaction.
    type Patch<'py> = (Option<Obj<'py>>, Vec<Reason>, bool);

    #[pyfunction]
    fn revision_fence<'py>(
        previous: &Obj<'py>,
        run: &Obj<'py>,
        cas: bool,
        lease_lost: &Obj<'py>,
    ) -> PyResult<Patch<'py>> {
        let old = previous.attr("metadata")?;
        let new = run.attr("metadata")?;
        let prior = old.field("plan_revision")?;
        let next = new.field("plan_revision")?;
        let version = checked_version(&next)?;
        let order = version.compare(checked_version(&prior)?)?;
        if order.is_gt() {
            return Err(PyValueError::new_err(
                "plan revision requires the original atomic publication CAS",
            ));
        }
        if order.is_lt()
            || (old.field("non_retryable")?.truthy()?
                && old
                    .field("recovery")?
                    .field("state")?
                    .eq("manual_reconciliation_required")?)
        {
            let issued = previous.attr("tool_calls")?;
            let ids = pyo3::types::PySet::empty(run.py())?;
            for entry in issued.entries()? {
                ids.add(entry?.attr("call_id")?)?;
            }
            for entry in run.attr("tool_calls")?.entries()? {
                let call = entry?;
                if call.attr("status")?.eq("running")? && !ids.contains(call.attr("call_id")?)? {
                    let reason = if order.is_lt() {
                        "plan revision superseded this tool admission"
                    } else {
                        "original effects require reconciliation before tool admission"
                    };
                    return Err(PyErr::from_value(lease_lost.call1((reason,))?));
                }
            }
            if order.is_lt() {
                return Ok((Some(version), Vec::new(), false));
            }
        }
        let empty = PyList::empty(run.py()).into_any();
        for key in [
            "history",
            "superseded_step_ids",
            "business_operation_step_ids",
        ] {
            if prior
                .get(key)?
                .as_ref()
                .unwrap_or(&empty)
                .ne(next.get(key)?.as_ref().unwrap_or(&empty))?
            {
                return Err(PyValueError::new_err(
                    "active revision history and execution fence are immutable",
                ));
            }
        }
        let mut restore = Vec::new();
        let original = rows(&prior, "attempts")?;
        let attempts = rows(&next, "attempts")?;
        if attempts.get_slice(0, original.len()).ne(&original)? {
            if cas {
                return Err(PyValueError::new_err(
                    "original revision attempts cannot be removed or edited",
                ));
            }
            restore.push("attempts");
        } else if !cas && original.len() != attempts.len() {
            return Err(PyValueError::new_err(
                "re-decomposition attempts require the original snapshot CAS",
            ));
        }
        let limits = prior.field("limits")?;
        if !limits.is_none() && next.field("limits")?.ne(limits)? {
            if cas {
                return Err(PyValueError::new_err(
                    "original revision limits cannot change",
                ));
            }
            restore.push("limits");
        }
        Ok((None, restore, new.field("plan")?.ne(old.field("plan")?)?))
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(selection_round, m)?)?;
        m.add_function(wrap_pyfunction!(revision_fence, m)?)?;
        m.add_function(wrap_pyfunction!(revision_proposal, m)?)?;
        m.add_function(wrap_pyfunction!(revision_reserved, m)?)?;
        m.add("SELECTION_MAX_ROUNDS", MAX_ROUNDS)?;
        m.add_function(wrap_pyfunction!(revision_version, m)?)?;
        m.add_function(wrap_pyfunction!(selection_history_valid, m)?)?;
        m.add_function(wrap_pyfunction!(selection_transition, m)?)?;
        Ok(())
    }
}

#[test]
fn selection_prefix_and_settlement_remain_bound() {
    use serde_json::json;
    let mut before = json!({"schema":"plan_selection.v1","phase":"evaluating","round":2,
        "history":[{"round":1}],"policy":{"budget_units":10,"deadline_ms":30}});
    let verify = |record: &serde_json::Value| {
        history_valid(&record, true, |row, prefix| {
            Ok(row["round"] == prefix.len() + 1)
        })
        .unwrap()
    };
    assert!(verify(&before));
    let mut after = before.clone();
    after["phase"] = json!("evaluated");
    after["decision"] = json!({"status":"UNKNOWN"});
    let valid =
        |next: &serde_json::Value| settle(&&before, &next, |_, _| Ok(true)).unwrap().is_none();
    assert!(valid(&after));
    after["selected_candidate_id"] = json!("winner");
    after["decision"]["selected_candidate_id"] = json!("winner");
    assert!(!valid(&after));
    after["decision"]["status"] = json!("FEASIBLE");
    assert!(valid(&after));
    after["policy"]["deadline_ms"] = json!(31);
    assert!(!valid(&after));
    before["history"][0]["round"] = json!(2);
    assert!(!verify(&before));
}
