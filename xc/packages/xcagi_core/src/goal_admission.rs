//! Replay one original inventory job, in the spirit of Codex's
//! rollout_reconstruction: never fall back to an older settled response.
//! The host supplies canonical bytes, goal ownership and the settled SQL call IDs.
use crate::{context::View, outcomes::Receipt};

fn matches_review<V: View>(
    call: &V,
    field: impl Fn(&'static str) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    Ok(call.field("verification_job_id")?.same(&field("job_id")?)?
        && call
            .field("verification_input_digest")?
            .same(&field("input_digest")?)?)
}

pub fn settled_review<V: View>(job: &V, call: &V, version: &V) -> Result<bool, V::Error> {
    Ok(call.field("purpose")?.equals("verification")?
        && call.field("state")?.equals("completed")?
        && matches_review(call, |key| job.field(key))?
        && call.field("verification_version")?.same(version)?)
}

pub fn review_output<V: View>(
    call: &V,
    digest: impl FnOnce(&V) -> Result<V, V::Error>,
) -> Result<Option<V>, V::Error> {
    let raw = call.field("verification_response")?;
    Ok((raw.is_object()
        && call
            .field("verification_response_digest")?
            .same(&digest(&raw)?)?)
    .then_some(raw))
}

/// Pinned recovery never falls through to a different settled request.
/// Legacy records may have no version, but still require both identifiers.
pub fn replay_eligible<V: Receipt>(
    call: &V,
    field: impl Fn(&'static str) -> Result<V, V::Error>,
    batch: &V,
    version: &V,
    pinned: bool,
    digest: impl FnOnce(&V) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    if call.field("state")?.string() != Some("completed")
        || !call.field("verification_response")?.is_object()
        || !matches_review(call, field)?
        || ((pinned || !batch.is_null()) && !call.field("verification_batch_id")?.same(batch)?)
    {
        return Ok(false);
    }
    let Some(raw) = review_output(call, digest)? else {
        return Ok(false);
    };
    Ok(!pinned
        || (call.field("purpose")?.string() == Some("verification")
            && call.field("verification_version")?.same(version)?
            && call.yes("model_identity_verified")?
            && call.field("reconciled_response")?.same(&raw)?))
}

pub fn unique_unknown<K, V: Receipt>(
    rows: impl IntoIterator<Item = (K, V)>,
) -> Result<Option<K>, V::Error> {
    let mut found = None;
    for (key, row) in rows {
        let state = row.field("state")?;
        state.hash_check()?;
        match state.string() {
            Some("completed" | "failed") => (),
            Some("unknown") if found.is_none() => found = Some(key),
            _ => return Ok(None),
        }
    }
    Ok(found)
}

/// Late data may fill a gap, but every earlier digest and body must agree.
pub fn original_response<V: Receipt>(
    call: &V,
    row: &V,
    model: &V,
    digest: impl Fn(&V) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    if !row.is_object() {
        return Ok(false);
    }
    let observed = call.field("observed_model")?;
    let id = call.field("provider_response_id")?;
    if !row.field("model")?.same(model)?
        || !(observed.is_null() || observed.equals("")? || observed.same(model)?)
        || !row
            .field("status")?
            .string()
            .is_some_and(|v| crate::request::TERMINAL_STATES.contains(&v))
        || row.marked("fallback_used")?
        || row.marked("_fallback_used")?
        || (id.truthy()? && !row.field("id")?.same(&id)?)
    {
        return Ok(false);
    }
    let stamp = digest(row)?;
    for (key, raw) in [
        ("provider_response_digest", false),
        ("reconciled_response", true),
        ("verification_response", true),
        ("verification_response_digest", false),
        ("inventory_response", true),
        ("inventory_response_digest", false),
    ] {
        if let Some(value) = call.get(key)? {
            let expected = if raw { digest(&value)? } else { value };
            if !expected.same(&stamp)? {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

pub fn missing_inventory<V: Receipt>(call: &V) -> Result<bool, V::Error> {
    Ok(call.field("state")?.string() == Some("completed")
        && call.field("purpose")?.string() == Some("execution")
        && call.marked("inventory_job_id")?
        && call.field("reconciled_response")?.is_object()
        && call.get("inventory_response")?.is_none()
        && call.get("inventory_response_digest")?.is_none())
}

pub fn settled<V: Receipt>(
    call: &V,
    kind: &str,
    digest: impl FnOnce(&V) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    if call.field("state")?.string() != Some("completed") || !call.yes("model_identity_verified")? {
        return Ok(false);
    }
    let raw = call.field("reconciled_response")?;
    if !raw.is_object() {
        return Ok(false);
    }
    let (body, stamp) = match kind {
        "verification" => ("verification_response", "verification_response_digest"),
        "inventory" => ("inventory_response", "inventory_response_digest"),
        _ => return Ok(false),
    };
    Ok(call.field(body)?.same(&raw)? && call.field(stamp)?.same(&digest(&raw)?)?)
}

const REVIEW: &str = "runtime_goal_verification_task";
const INVENTORY: &str = "runtime_goal_inventory_task";
const PIN: &str = "model_checkpoint_request_id";
const REVIEW_SOURCE: &str = "independent_goal_verification";
const INVENTORY_SOURCE: &str = "independent_goal_inventory";

/// Preserve the difference between an absent optional record and a damaged
/// persisted mapping. Reading the latter must stop recovery at the original gate.
pub trait CheckpointFields: Receipt + crate::context::Meter {
    fn read(&self, key: &'static str) -> Result<Self, Self::Error> {
        self.field(key)
    }
    fn optional(&self, key: &'static str) -> Result<Self, Self::Error> {
        if self.truthy()? {
            self.read(key)
        } else {
            Ok(self.null())
        }
    }
    fn has_pin(&self) -> Result<bool, Self::Error> {
        Ok(self.get(PIN)?.is_some())
    }
}
impl CheckpointFields for &serde_json::Value {}

/// A stale observer can carry an earlier prefix. Never replace the committed
/// suffix or rebind the inventory that produced it (Codex replay checkpoint).
pub fn phase_history<V: CheckpointFields + crate::plan::Record>(
    prior: &V,
    target: &V,
    cas: bool,
    invalid: impl Fn(&'static str) -> V::Error,
) -> Result<Vec<(&'static str, V)>, V::Error> {
    let old = prior.field(INVENTORY)?;
    if cas && old.truthy()? {
        let new = target.field(INVENTORY)?;
        let changed = |keys: &[&'static str]| -> Result<bool, V::Error> {
            for &key in keys {
                if !new.field(key)?.same(&old.read(key)?)? {
                    return Ok(true);
                }
            }
            Ok(false)
        };
        if !new.is_object()
            || changed(&[
                "version",
                "job_id",
                "goal_digest",
                "input_digest",
                "answers",
            ])?
        {
            return Err(invalid("original goal inventory input cannot change"));
        }
        if old.read("state")?.equals("frozen")?
            && changed(&[
                "state",
                "phase",
                "request",
                "request_digest",
                "inventory_digest",
            ])?
        {
            return Err(invalid("frozen goal inventory cannot change"));
        }
    }
    let mut selected = Vec::new();
    for key in [
        "decomposition_plan_history",
        "decomposition_sdk_plan_history",
    ] {
        let a = prior.get(key)?;
        let b = target.get(key)?;
        let left = a.as_ref().and_then(View::list);
        let right = b.as_ref().and_then(View::list);
        if a.is_some() != left.is_some() || b.is_some() != right.is_some() {
            return Err(invalid("decomposition evidence history must be a list"));
        }
        let n = left.as_ref().map_or(0, ExactSizeIterator::len);
        let m = right.as_ref().map_or(0, ExactSizeIterator::len);
        for (x, y) in left.into_iter().flatten().zip(right.into_iter().flatten()) {
            if !x.identical(&y) && !x.same(&y)? {
                return Err(invalid("committed decomposition evidence cannot change"));
            }
        }
        if let Some(history) = (if m >= n { b } else { a }).filter(|_| n + m > 0) {
            selected.push((key, history));
        }
    }
    Ok(selected)
}

/// Codex rollout_reconstruction::select_input_compaction rejects an incomplete
/// newest boundary. A marked SQL claim likewise cannot fall back to older work.
pub fn checkpoint_claim<V: CheckpointFields>(
    meta: &V,
    review: bool,
    replay: bool,
    lookup: impl Fn(&V) -> Result<V, V::Error>,
    delivery: impl FnOnce(&V) -> Result<bool, V::Error>,
) -> Result<(&'static str, Option<V>), V::Error> {
    let queued = meta.field("_xiaox_queued_request")?;
    if !replay && !queued.optional("state")?.equals("queued")? {
        return Ok(("", None));
    }
    let current = meta.field("runtime_current_request_key")?;
    let admitted = lookup(&current)?;
    if !replay {
        let target = lookup(&queued.optional("request_key")?)?;
        if !queued.has_pin()? && !admitted.has_pin()? && !target.has_pin()? {
            return Ok(("", None));
        }
    }
    let id = admitted.optional(PIN)?;
    if replay && (!review || (id.is_null() && !queued.has_pin()?)) {
        return Ok(("", None));
    }
    let same = id.is_string()
        && id.truthy()?
        && id.same(&queued.optional(PIN)?)?
        && current.same(&queued.optional("request_key")?)?;
    let source = admitted.optional("source")?;
    if replay {
        return Ok(if same && source.equals(REVIEW_SOURCE)? {
            ("", Some(id))
        } else {
            ("replay", None)
        });
    }
    if !same || !admitted.field("state")?.equals("queued")? {
        return Ok(("identity", None));
    }
    let job = meta
        .field(if review { REVIEW } else { INVENTORY })?
        .optional("job_id")?;
    if !job.truthy()? || !admitted.field("digest")?.same(&job)? {
        return Ok(("changed", None));
    }
    if review && source.equals(REVIEW_SOURCE)? {
        return Ok((REVIEW_SOURCE, None));
    }
    if !review && source.equals(INVENTORY_SOURCE)? && !meta.marked(REVIEW)? {
        let contract = meta.field("runtime_goal_contract")?;
        if contract.is_object() && contract.truthy()? && !delivery(&contract)? {
            return Ok((INVENTORY_SOURCE, None));
        }
    }
    Ok(("phase", None))
}

pub fn recovery_exhausted<V: CheckpointFields>(
    call: &V,
    job: impl FnOnce(&'static str) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    let (key, field) = if call.read("purpose")?.equals("verification")? {
        (REVIEW, "attempts")
    } else {
        (INVENTORY, "recovery_count")
    };
    let count = job(key)?.read(field)?;
    Ok(count.clone().count(0)?.is_none() || count.count(3)?.is_some())
}

pub fn checkpoint_kind<V: CheckpointFields>(
    meta: &V,
    call: &V,
    idle: impl FnOnce() -> Result<bool, V::Error>,
    delivery: impl FnOnce(&V) -> Result<bool, V::Error>,
) -> Result<&'static str, V::Error> {
    if !call.read("gateway_kind")?.equals("market")? || !call.marked("receipt_endpoint")? {
        return Ok("");
    }
    match call.field("purpose")?.string() {
        Some("verification") => Ok("verification"),
        Some("execution")
            if !meta.marked(REVIEW)?
                && !delivery(&meta.field("runtime_goal_contract")?)?
                && idle()? =>
        {
            Ok("inventory")
        }
        _ => Ok(""),
    }
}

pub fn failed_wait<V: CheckpointFields>(result: &V, id: &V, call: &V) -> Result<bool, V::Error> {
    if !result.read("pending_model_checkpoint")?.same(id)?
        || !call.read("state")?.equals("failed")?
    {
        return Ok(false);
    }
    let gateway = call.field("gateway_receipt_state")?;
    if gateway.equals("failed")? {
        let proof = call.field("reconciled_rejection")?;
        let mut count = 0;
        proof.visit_children(|_| count += 1);
        return Ok(proof.is_object()
            && count == 3
            && proof.field("state")?.equals("failed")?
            && proof.field("client_request_id")?.same(id)?
            && proof.field("retry_safe")?.is_true());
    }
    if !gateway.equals("completed")? {
        return Ok(false);
    }
    if call.field("reconciled_rejection")?.is_object() {
        return Ok(true);
    }
    let state = call.field("reconciled_response")?.optional("status")?;
    state.hash_check()?;
    Ok(matches!(state.string(), Some("failed" | "incomplete")))
}

/// Only a terminal generation may resume a review. Inventory work belongs
/// to a pre-turn phase. The host provides its serialized phase/batch marker
/// and the original runtime ledger, only when that branch is reached.
pub fn checkpoint<V: Receipt>(
    job: &V,
    runtime: &V,
    call: &V,
    version: &V,
    marker: impl FnOnce(bool) -> Result<V, V::Error>,
    progress: impl FnOnce() -> Result<V, V::Error>,
    terminal: impl FnOnce() -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    let purpose = call.field("purpose")?;
    let review = purpose.string() == Some("verification");
    let expected = marker(review)?;
    if review {
        if !call.field("verification_batch_id")?.same(&expected)?
            || !progress()?.same(&expected)?
            || !terminal()?
        {
            return Ok(false);
        }
        let state = job.field("state")?;
        state.hash_check()?;
        Ok((state.equals("pending")? || state.equals("running")?)
            && job
                .field("generation")?
                .same(&runtime.field("generation")?)?
            && matches_review(call, |key| job.field(key))?
            && job.field("version")?.same(version)?
            && call.field("verification_version")?.same(version)?
            && job.marked("job_id")?
            && job.marked("input_digest")?)
    } else {
        Ok(purpose.string() == Some("execution")
            && !runtime.marked("runtime_attempt")?
            && !runtime.marked("thread_id")?
            && job.field("state")?.string() == Some("running")
            && job
                .field("generation")?
                .same(&runtime.field("generation")?)?
            && job.marked("job_id")?
            && call
                .field("inventory_job_id")?
                .same(&job.field("job_id")?)?
            && expected.truthy()?
            && call.field("inventory_phase")?.same(&expected)?
            && job.marked("request_digest")?
            && call
                .field("inventory_request_digest")?
                .same(&job.field("request_digest")?)?)
    }
}

#[cfg(feature = "python")]
pub(crate) use python::{register, settled_review_available};
#[cfg(feature = "python")]
mod python {
    use super::CheckpointFields;
    use crate::memory_graph::object;
    use crate::runtime_receipts::attr;
    use crate::verification::{child, flag, text, Row};
    use pyo3::intern;
    use pyo3::{
        prelude::*,
        types::{PyDict, PyInt, PyList, PySet, PyString},
    };
    use std::collections::HashMap;

    type Call = (Py<PyAny>, Py<PyDict>, bool);

    #[derive(Default)]
    struct Phase {
        pending: bool,
        completed: Vec<Call>,
        failed: Vec<Py<PyAny>>,
    }

    #[pyclass(frozen, module = "xcagi_core")]
    struct InventoryLedger {
        phases: HashMap<String, Phase>,
        #[pyo3(get)]
        foreign: bool,
        settled: bool,
    }

    fn metered(row: &Row<'_>) -> PyResult<bool> {
        let cost = dict_field!(row, "cost_units");
        Ok(cost.is_exact_instance_of::<PyInt>() && cost.ge(0)? && child(row, "usage")?.is_some())
    }

    #[pymethods]
    impl InventoryLedger {
        #[new]
        fn new(rows: &Row<'_>, job_id: &Value<'_>, completed: &Bound<'_, PySet>) -> PyResult<Self> {
            let mut phases = HashMap::<String, Phase>::new();
            let (mut foreign, mut settled) = (false, true);
            for (key, row) in rows.iter() {
                let row = row.cast_into::<PyDict>()?;
                if !dict_field!(&row, "inventory_job_id").eq(job_id)? {
                    foreign = true;
                    continue;
                }
                let state = dict_field!(&row, "state");
                let status = state.extract::<&str>().unwrap_or_default();
                let accounted = matches!(status, "failed" | "completed") && metered(&row)?;
                settled &= accounted;
                let Ok(name) = dict_field!(&row, "inventory_phase").extract::<String>() else {
                    continue;
                };
                let phase = phases.entry(name).or_default();
                match status {
                    "reserved" | "unknown" => phase.pending = true,
                    "completed" => {
                        let witnessed = accounted && completed.contains(&key)?;
                        phase
                            .completed
                            .push((key.unbind(), row.unbind(), witnessed));
                    }
                    "failed" if accounted => phase.failed.push(key.unbind()),
                    _ => {}
                }
            }
            Ok(Self {
                phases,
                foreign,
                settled,
            })
        }

        fn recoverable(&self, job: &Row<'_>, metadata: &Row<'_>) -> PyResult<bool> {
            let generation = dict_field!(job, "generation");
            let attempts = dict_field!(job, "recovery_count");
            let frozen = text(job, "state", "frozen")?;
            Ok(!self.foreign
                && (frozen || (self.settled && text(job, "state", "running")?))
                && generation.is_exact_instance_of::<PyInt>()
                && generation.eq(dict_field!(metadata, "generation"))?
                && attempts.is_exact_instance_of::<PyInt>()
                && attempts.ge(0)?
                && attempts.lt(3)?
                && !dict_field!(metadata, "model_reconciliation_required").is_truthy()?)
        }

        fn original<'py>(
            &self,
            name: &str,
            job: &Row<'py>,
            request: &Value<'py>,
            digest: &Value<'py>,
        ) -> PyResult<Option<(Value<'py>, Row<'py>)>> {
            use pyo3::exceptions::{PyBlockingIOError, PyValueError};
            let Some(phase) = self.phases.get(name) else {
                return Ok(None);
            };
            if phase.pending {
                return Err(PyBlockingIOError::new_err("pending"));
            }
            let (id, row, witnessed) = match phase.completed.as_slice() {
                [] => return Ok(None),
                [only] => only,
                _ => return Err(PyValueError::new_err("duplicate")),
            };
            let row = row.bind(job.py());
            let wire = dict_field!(row, "inventory_wire_digest");
            let raw = dict_field!(row, "inventory_response");
            if !*witnessed
                || !text(row, "purpose", "execution")?
                || !dict_field!(row, "inventory_input_digest")
                    .eq(dict_field!(job, "input_digest"))?
                || !dict_field!(row, "inventory_version").eq(dict_field!(job, "version"))?
                || !dict_field!(row, "inventory_request_digest").eq(request)?
                || !flag(row, "model_identity_verified", true)?
                || !wire.is_instance_of::<PyString>()
                || wire.len()? != 64
                || !raw.is_instance_of::<PyDict>()
                || !dict_field!(row, "inventory_response_digest").eq(digest.call1((raw,))?)?
            {
                return Err(PyValueError::new_err("invalid original"));
            }
            Ok(Some((id.bind(job.py()).clone(), row.clone())))
        }

        fn safe_failures(&self, py: Python<'_>, names: Vec<String>) -> Vec<Py<PyAny>> {
            names
                .iter()
                .filter_map(|n| self.phases.get(n))
                .flat_map(|phase| &phase.failed)
                .map(|key| key.clone_ref(py))
                .collect()
        }
    }

    /// The read-only reviewer must account for each original exactly once.
    #[pyfunction]
    fn inventory_review_valid(
        obligations: &Bound<'_, PyList>,
        review: &Value<'_>,
    ) -> PyResult<bool> {
        let py = review.py();
        if attr!(review, "omissions").is_truthy()? || attr!(review, "unresolved").is_truthy()? {
            return Ok(false);
        }
        let pending = PySet::empty(py)?;
        let id = intern!(py, "goal_id");
        for row in obligations {
            pending.add(row.get_item(id)?)?;
        }
        for row in attr!(review, "obligations").cast::<PyList>()? {
            if !attr!(row, "verdict").eq("supported")? || !pending.discard(row.getattr(id)?)? {
                return Ok(false);
            }
        }
        Ok(pending.is_empty())
    }

    #[pyfunction]
    fn inventory_pristine(
        run: &Value<'_>,
        metadata: &Row<'_>,
        ledger: &InventoryLedger,
    ) -> PyResult<bool> {
        if dict_field!(metadata, "calls").is_truthy()?
            || dict_field!(metadata, "thread_id").is_truthy()?
            || attr!(run, "tool_calls").is_truthy()?
        {
            return Ok(false);
        }
        for step in attr!(run, "steps").try_iter()? {
            let step = step?;
            if attr!(step, "attempt_count").is_truthy()?
                || matches!(
                    attr!(step, "status").extract::<&str>(),
                    Ok("completed" | "failed" | "running")
                )
            {
                return Ok(false);
            }
        }
        let events = attr!(run, "events");
        Ok(!inventory_event(&events, "runtime.xiaox.turn.started", None)? && !ledger.foreign)
    }

    #[pyfunction]
    fn inventory_event(
        events: &Value<'_>,
        kind: &str,
        expected: Option<&Row<'_>>,
    ) -> PyResult<bool> {
        for event in events.try_iter()? {
            if matches_event(&event?, kind, expected)? {
                return Ok(true);
            }
        }
        Ok(false)
    }

    fn matches_event(event: &Value<'_>, kind: &str, expected: Option<&Row<'_>>) -> PyResult<bool> {
        if !attr!(event, "event_type").eq(kind)? {
            return Ok(false);
        }
        if let Some(fields) = expected {
            let row = attr!(event, "data").cast_into::<PyDict>()?;
            for (key, value) in fields {
                let seen = row
                    .get_item(key)?
                    .unwrap_or_else(|| event.py().None().into_bound(event.py()));
                if !seen.eq(value)? {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }

    /// Bind only a unique matching freeze. Later execution must not affect its proof.
    #[pyfunction]
    fn inventory_freeze_error(
        events: &Bound<'_, PyList>,
        frozen: &Row<'_>,
        ids: &Bound<'_, PySet>,
        allowed: &Bound<'_, PySet>,
    ) -> PyResult<&'static str> {
        let py = events.py();
        let kind = intern!(py, "event_type");
        let mut position = None;
        for (i, event) in events.iter().enumerate() {
            if matches_event(&event, "runtime.goal.inventory.frozen", Some(frozen))?
                && position.replace(i).is_some()
            {
                return Ok("identity");
            }
        }
        let Some(end) = position else {
            return Ok("identity");
        };
        let completed = PySet::empty(py)?;
        for event in events.iter().take(end) {
            let request = || -> PyResult<_> {
                Ok(dict_field!(
                    attr!(event, "data").cast_into::<PyDict>()?,
                    "request_id"
                ))
            };
            match event.getattr(kind)?.extract::<&str>() {
                Ok("runtime.model.completed") => completed.add(request()?)?,
                Ok("runtime.model.started") if !allowed.contains(request()?)? => {
                    return Ok("order")
                }
                Ok("runtime.xiaox.turn.started") => return Ok("order"),
                _ => {}
            }
        }
        Ok(if completed.eq(ids)? { "" } else { "order" })
    }

    #[pyfunction]
    fn inventory_request_allowed(
        job: &Row<'_>,
        metadata: &Row<'_>,
        body: &Row<'_>,
        job_id: &Bound<'_, PyAny>,
    ) -> PyResult<bool> {
        if !text(metadata, "active_phase", "goal_inventory")?
            || !text(job, "state", "running")?
            || !dict_field!(job, "generation").eq(dict_field!(metadata, "generation"))?
            || !dict_field!(job, "job_id").eq(job_id)?
            || !(text(job, "phase", "extract")? || text(job, "phase", "review")?)
        {
            return Ok(false);
        }
        for (key, value) in body.iter() {
            let allowed = match key.extract::<&str>().ok() {
                Some("input" | "model" | "max_output_tokens") => true,
                Some("tools") => value.cast::<PyList>().is_ok_and(|v| v.is_empty()),
                Some(k @ ("store" | "stream" | "disable_fallbacks")) => {
                    flag(body, k, k == "disable_fallbacks")?
                }
                Some("num_retries") => value.is_exact_instance_of::<PyInt>() && value.eq(0)?,
                _ => false,
            };
            if !allowed {
                return Ok(false);
            }
        }
        // Only the provider envelope may vary. The host independently rebuilds the stored request.
        let Some(request) = child(job, "request")? else {
            return Ok(false);
        };
        dict_field!(body, "input").eq(dict_field!(&request, "input"))
    }

    pub(crate) fn settled_review_call(
        job: &Row<'_>,
        call: &Row<'_>,
        version: &Bound<'_, PyAny>,
    ) -> PyResult<bool> {
        super::settled_review(job.as_any(), call.as_any(), version)
    }
    pub(crate) fn review_response<'py>(
        call: &Row<'py>,
        digest: &Bound<'py, PyAny>,
    ) -> PyResult<Option<Row<'py>>> {
        super::review_output(call.as_any(), |row| digest.call1((row,)))?
            .map(|value| Ok(value.cast_into::<PyDict>()?))
            .transpose()
    }
    type Value<'py> = Bound<'py, PyAny>;

    // Resume binds the segment envelope to the plan before examining SQL calls.
    #[pyfunction]
    fn segment_checkpoint_error(
        job: &Row<'_>,
        metadata: &Row<'_>,
        checkpoint: &Value<'_>,
        plan: Option<&Value<'_>>,
        identity: &Value<'_>,
        policy: (Value<'_>, Value<'_>, Value<'_>),
    ) -> PyResult<&'static str> {
        let (version, digest, input) = &policy;
        let Ok(row) = checkpoint.cast::<PyDict>() else {
            return Ok("envelope");
        };
        let fields = ["input", "plan_digest", "responses", "digest"];
        if row.len() != fields.len() {
            return Ok("envelope");
        }
        for key in fields {
            if !row.contains(key)? {
                return Ok("envelope");
            }
        }
        let saved = checkpoint.get_item("input")?;
        let responses = checkpoint.get_item("responses")?;
        let Ok(segments) = responses.cast::<PyList>() else {
            return Ok("envelope");
        };
        if let Some(p) = plan {
            if !saved.eq(identity)?
                || !checkpoint
                    .get_item("plan_digest")?
                    .eq(p.get_item("digest")?)?
                || segments.len() > p.get_item("groups")?.len()?
            {
                return Ok("envelope");
            }
        }
        let data = row.copy()?;
        let stamp = data.call_method1("pop", ("digest",))?;
        if !stamp.eq(digest.call1((data,))?)? {
            return Ok("envelope");
        }
        if !saved.eq(input.call1((job,))?)?
            || !dict_field!(job, "input_digest")
                .extract::<&str>()
                .is_ok_and(|s| !s.is_empty())
            || !dict_field!(job, "version").eq(version)?
        {
            return Ok("job");
        }
        let calls = dict_field!(metadata, "model_requests");
        let calls = if calls.is_truthy()? {
            calls.cast_into::<PyDict>()?
        } else {
            PyDict::new(job.py())
        };
        segment_proof_error(job, &calls, segments, version, digest, plan.is_some())
    }

    /// Each segment must have one settled SQL original. Compare full payloads even
    /// when the stored digest matches. The index lives only for this snapshot.
    #[pyfunction]
    fn segment_proof_error(
        job: &Row<'_>,
        calls: &Row<'_>,
        segments: &Bound<'_, PyList>,
        version: &Value<'_>,
        digest: &Value<'_>,
        restoring: bool,
    ) -> PyResult<&'static str> {
        let mut originals: HashMap<String, Vec<_>> = HashMap::new();
        for (key, item) in calls.iter() {
            let Ok(call) = item.cast::<PyDict>() else {
                continue;
            };
            if !settled_review_call(job, call, version)? {
                continue;
            }
            if let Ok(stamp) = dict_field!(call, "verification_response_digest").extract::<String>()
            {
                originals
                    .entry(stamp)
                    .or_default()
                    .push((key, dict_field!(call, "verification_response")));
            }
        }
        let seen = PySet::empty(job.py())?;
        let ids = PySet::empty(job.py())?;
        for item in segments.iter() {
            let Ok(row) = item.cast::<PyDict>() else {
                return Ok("shape");
            };
            let Some(raw) = child(row, "response")? else {
                return Ok("shape");
            };
            let stamp = digest.call1((&raw,))?;
            let intact = dict_field!(row, "digest").eq(&stamp)?;
            if restoring && (row.len() != 2 || !intact) {
                return Ok("shape");
            }
            let id = dict_field!(&raw, "id");
            if !id.is_instance_of::<PyString>() || !id.is_truthy()? {
                return Ok("id");
            }
            let mut found = None;
            if let Some(rows) = originals.get(stamp.extract::<&str>()?) {
                for (key, response) in rows {
                    if response.eq(&raw)? && found.replace(key).is_some() {
                        return Ok("proof");
                    }
                }
            }
            let Some(key) = found else { return Ok("proof") };
            if !intact || seen.contains(key)? || ids.contains(&id)? {
                return Ok("proof");
            }
            seen.add(key)?;
            ids.add(id)?;
        }
        Ok("")
    }

    pub(crate) fn settled_review_available(
        job: &Row<'_>,
        calls: &Row<'_>,
        batch: &str,
        version: &Value<'_>,
        digest: &Value<'_>,
    ) -> PyResult<bool> {
        for (_, item) in calls.iter() {
            let call = item.cast::<PyDict>()?;
            if settled_review_call(job, call, version)?
                && (batch.is_empty() || dict_field!(call, "verification_batch_id").eq(batch)?)
                && review_response(call, digest)?.is_some()
            {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// Codex reconstruct_rollout scans newest first. Queued XCAGI recovery
    /// instead pins the exact SQL request, identity and reconciled response.
    #[pyfunction]
    fn replay_review_call<'py>(
        job: &Row<'py>,
        calls: &Row<'py>,
        batch: &Value<'py>,
        version: &Value<'py>,
        digest: &Value<'py>,
        checkpoint: &Value<'py>,
    ) -> PyResult<Option<Row<'py>>> {
        let pinned = !checkpoint.is_none();
        let eligible = |item: Value<'py>| -> PyResult<Option<Row<'py>>> {
            let call = item.cast::<PyDict>()?;
            Ok(super::replay_eligible(
                call.as_any(),
                |key| job.as_any().get_item(key),
                batch,
                version,
                pinned,
                |row| digest.call1((row,)),
            )?
            .then(|| call.clone()))
        };
        if pinned {
            return match calls.get_item(checkpoint)? {
                Some(item) if item.is_truthy()? => eligible(item),
                _ => Ok(None),
            };
        }
        for item in calls
            .call_method0("values")?
            .call_method0("__reversed__")?
            .try_iter()?
        {
            if let Some(row) = eligible(item?)? {
                return Ok(Some(row));
            }
        }
        Ok(None)
    }

    #[pyfunction]
    fn unique_unknown_request<'py>(calls: &Value<'py>) -> PyResult<Option<Value<'py>>> {
        let Ok(rows) = calls.cast::<PyDict>() else {
            return Ok(None);
        };
        super::unique_unknown(rows.iter())
    }
    /// A late response may only fill in missing evidence. Unlike a fresh model
    /// response, it must agree with every earlier witness, including legacy jobs.
    #[pyfunction]
    fn original_model_response<'py>(
        call: &Row<'py>,
        terminal: &Value<'py>,
        response_model: &Value<'py>,
        digest: &Value<'py>,
    ) -> PyResult<Option<Row<'py>>> {
        if super::original_response(call.as_any(), terminal, response_model, |value| {
            digest.call1((value,))
        })? {
            return Ok(Some(terminal.cast::<PyDict>()?.clone()));
        }
        Ok(None)
    }
    /// Like Codex select_input_compaction, resume only at the current complete
    /// boundary. XCAGI requires a matching job generation, phase and input.
    #[pyfunction]
    fn checkpoint_matches(
        job: &Row<'_>,
        runtime: &Row<'_>,
        call: &Row<'_>,
        version: &Value<'_>,
    ) -> PyResult<bool> {
        let py = job.py();
        super::checkpoint(
            job.as_any(),
            runtime.as_any(),
            call.as_any(),
            version,
            |review| {
                if review {
                    let batch = dict_field!(job, "batch_checkpoint");
                    let Ok(saved) = batch.cast::<PyDict>() else {
                        return Ok(py.None().into_bound(py));
                    };
                    let reports = dict_field!(saved, "reports");
                    let n = if reports.is_truthy()? {
                        reports.len()?
                    } else {
                        0
                    };
                    Ok(format!("batch-{n}").into_pyobject(py)?.into_any())
                } else {
                    let phase = dict_field!(job, "phase");
                    match job.get_item("batch")? {
                        Some(batch) => Ok(format!("{phase}:{batch}").into_pyobject(py)?.into_any()),
                        None => Ok(phase),
                    }
                }
            },
            || {
                let progress = dict_field!(job, "progress");
                if progress.is_truthy()? {
                    crate::agent_turn::read_field(&progress, pyo3::intern!(py, "batch_id").as_any())
                } else {
                    Ok(py.None().into_bound(py))
                }
            },
            || crate::agent_turn::native_terminal_observed(runtime),
        )
    }

    #[pyfunction]
    fn settled_checkpoint(call: &Row<'_>, kind: &str, digest: &Value<'_>) -> PyResult<bool> {
        super::settled(call.as_any(), kind, |value| digest.call1((value,)))
    }
    impl super::CheckpointFields for Value<'_> {
        fn read(&self, key: &'static str) -> PyResult<Self> {
            if self.is_instance_of::<PyDict>() {
                crate::context::View::field(self, key)
            } else {
                self.call_method1("get", (key,))
            }
        }
        fn has_pin(&self) -> PyResult<bool> {
            Ok(self.is_truthy()? && self.contains(super::PIN)?)
        }
    }
    #[pyfunction]
    fn phase_history<'py>(
        prior: &Row<'py>,
        target: &Row<'py>,
        cas: bool,
    ) -> PyResult<Vec<(&'static str, Value<'py>)>> {
        super::phase_history(
            prior.as_any(),
            target.as_any(),
            cas,
            pyo3::exceptions::PyValueError::new_err,
        )
    }
    // Codex update_thread_goal binds edits to an observed generation. XCAGI also
    // freezes decomposition, policy, model usage and delivery before stale writes.
    #[pyfunction]
    fn restore_phase_evidence<'py>(
        prior: &Row<'py>,
        target: &Row<'py>,
        cas: bool,
        require_inventory: &Value<'py>,
    ) -> PyResult<()> {
        use crate::schema::clone_contract;
        use pyo3::exceptions::PyValueError;
        for key in [
            "trace_quality_contract",
            "decomposition_quality_contract",
            "runtime_decomposition_policy",
            "runtime_decomposition_policy_digest",
            "_xiaox_developer_instructions",
            "runtime_developer_instruction_digest",
            "runtime_replanning_strategy_digest",
            "runtime_planning_source_sha",
        ] {
            if let Some(saved) = prior.get_item(key)? {
                if let Some(new) = target.get_item(key)? {
                    if new.ne(&saved)? {
                        return Err(PyValueError::new_err(
                            "frozen quality contract cannot change",
                        ));
                    }
                }
                target.set_item(key, clone_contract(&saved)?)?;
            }
        }
        let restore = |key: &str, exact: bool| -> PyResult<()> {
            if let Some(saved) = prior.get_item(key)? {
                target.set_item(key, clone_contract(&saved)?)?;
            } else if exact && target.contains(key)? {
                target.del_item(key)?;
            }
            Ok(())
        };
        let original = dict_field!(prior, "runtime_goal_contract");
        if !original.is_none() {
            if cas {
                if let Some(new) = target.get_item("runtime_goal_contract")? {
                    if new.ne(&original)? {
                        if !original.call_method1("get", ("obligations",))?.is_none()
                            || new.call_method1("get", ("obligations",))?.is_none()
                        {
                            return Err(PyValueError::new_err(
                                "original goal contract cannot change",
                            ));
                        }
                        require_inventory.call0()?;
                    }
                }
            } else {
                for key in [
                    "runtime_goal_contract",
                    "runtime_goal_digest",
                    super::INVENTORY,
                ] {
                    restore(key, true)?;
                }
            }
        }
        for (key, history) in phase_history(prior, target, cas)? {
            target.set_item(key, clone_contract(&history)?)?;
        }
        if !cas {
            for key in [
                "xiaox_runtime",
                "runtime_requests",
                "runtime_current_request_key",
                "runtime_goal_verification_task",
                "runtime_goal_verification",
                "delivery_receipts",
                "delivery_acceptances",
            ] {
                restore(key, key == "runtime_current_request_key")?;
            }
        }
        Ok(())
    }

    #[pyfunction]
    fn checkpoint_claim<'py>(
        meta: &Row<'py>,
        review: bool,
        replay: bool,
        delivery: &Value<'py>,
    ) -> PyResult<(&'static str, Option<Value<'py>>)> {
        let requests = dict_field!(meta, "runtime_requests");
        super::checkpoint_claim(
            meta.as_any(),
            review,
            replay,
            |key| {
                if requests.is_truthy()? {
                    crate::agent_turn::read_field(&requests, key)
                } else {
                    Ok(meta.py().None().into_bound(meta.py()))
                }
            },
            |contract| delivery.call1((contract,))?.is_truthy(),
        )
    }

    #[pyfunction]
    fn checkpoint_exhausted<'py>(meta: &Row<'py>, call: &Value<'py>) -> PyResult<bool> {
        super::recovery_exhausted(call, |key| meta.as_any().get_item(key))
    }

    #[pyfunction]
    fn checkpoint_kind<'py>(
        meta: &Row<'py>,
        call: &Value<'py>,
        idle: &Value<'py>,
        delivery: &Value<'py>,
        version: &Value<'py>,
    ) -> PyResult<&'static str> {
        let kind = super::checkpoint_kind(
            meta.as_any(),
            call.as_any(),
            || idle.call0()?.is_truthy(),
            |contract| Ok(contract.is_truthy()? && delivery.call1((contract,))?.is_truthy()?),
        )?;
        let job = match kind {
            "verification" => super::REVIEW,
            "inventory" => super::INVENTORY,
            _ => return Ok(""),
        };
        let Some(job) = meta.get_item(job)? else {
            return Ok("");
        };
        if !job.is_truthy()? {
            return Ok("");
        }
        let runtime = meta.as_any().get_item("xiaox_runtime")?;
        Ok(
            if checkpoint_matches(
                job.cast::<PyDict>()?,
                runtime.cast::<PyDict>()?,
                call.cast::<PyDict>()?,
                version,
            )? {
                kind
            } else {
                ""
            },
        )
    }

    #[pyfunction]
    fn failed_checkpoint<'py>(
        result: &Value<'py>,
        id: &Value<'py>,
        call: &Value<'py>,
    ) -> PyResult<bool> {
        super::failed_wait(result, id, call)
    }

    // A wait pins one request. After restart, never substitute another
    // completed request, even if its inventory phase and digest match.
    #[pyfunction]
    fn checkpoint_wait<'py>(
        run: &Value<'py>,
        rows: &Value<'py>,
        request_id: &Value<'py>,
        pending: bool,
        reconcile: &Value<'py>,
        kind: &Value<'py>,
        digest: &Value<'py>,
    ) -> PyResult<Option<Value<'py>>> {
        let (key, call) = if pending {
            let meta = attr!(run, "metadata");
            let runtime = meta.read("xiaox_runtime")?;
            let calls = runtime.optional("model_requests")?;
            if reconcile.call1((run,))?.is_truthy()?
                || meta.read("stream_interruption")?.is_truthy()?
                || runtime.optional("waiting_input")?.is_truthy()?
            {
                return Ok(None);
            }
            let Some(key) = unique_unknown_request(&calls)?.filter(|key| !key.is_none()) else {
                return Ok(None);
            };
            let call = calls.get_item(&key)?;
            (key, call)
        } else {
            let result = attr!(run, "final_output").read("xiaox_result")?;
            let runtime = attr!(run, "metadata").read("xiaox_runtime")?;
            if !request_id.is_truthy()?
                || !result
                    .optional("pending_model_checkpoint")?
                    .eq(request_id)?
            {
                return Ok(None);
            }
            let calls = runtime.optional("model_requests")?;
            let mut call = if calls.is_truthy()? {
                crate::agent_turn::read_field(&calls, request_id)?
            } else {
                calls
            };
            if !call.is_truthy()? {
                call = PyDict::new(run.py()).into_any();
            }
            (request_id.clone(), call)
        };
        let phase = kind.call1((run, &call, rows))?;
        Ok((phase.is_truthy()?
            && (pending || settled_checkpoint(call.cast()?, phase.extract()?, digest)?))
        .then_some(key))
    }

    #[pyfunction]
    fn close_checkpoint<'py>(
        run: &Value<'py>,
        request_id: &Value<'py>,
        call: &Value<'py>,
    ) -> PyResult<()> {
        let py = run.py();
        let mut result = attr!(run, "final_output").read("xiaox_result")?;
        if !result.is_truthy()? {
            result = PyDict::new(py).into_any();
        }
        if !attr!(run, "status").eq("blocked")? || !failed_checkpoint(&result, request_id, call)? {
            return Ok(());
        }
        let diagnostic = call.read("diagnostic")?;
        let detail = |field, default: &'static str| -> PyResult<Value<'py>> {
            if call.read("reconciled_rejection")?.is_truthy()? {
                let value = diagnostic.optional(field)?;
                if value.is_truthy()? {
                    return Ok(value);
                }
            }
            Ok(PyString::new(py, default).into_any())
        };
        let message = detail(
            "failure_reason",
            "已核对原模型请求的终态与计量，该请求未完成。",
        )?;
        let reason = detail("failure_kind", "model_checkpoint_failed")?;
        let updates = object!(py; exit_status:"model_checkpoint_failed", execution_state:"blocked",
            error_code:reason, error:&message, output:&message, resume_required:false, retryable:false,
            reconciliation_required:false, needs_verification:false, settled_model_checkpoint:request_id);
        // Snapshot all returned aliases before touching the original result.
        let mut targets = vec![result];
        let requests = attr!(run, "metadata").read("runtime_requests")?;
        if requests.is_truthy()? {
            for row in requests.call_method0("values")?.try_iter()? {
                if let Ok(row) = row?.cast_into::<PyDict>() {
                    if dict_field!(&row, "state").eq("returned")? {
                        targets.push(dict_field!(&row, "result"));
                    }
                }
            }
        }
        let pin = intern!(py, "pending_model_checkpoint");
        for target in targets {
            let Ok(row) = target.cast::<PyDict>() else {
                continue;
            };
            if dict_field!(row, "pending_model_checkpoint").eq(request_id)? {
                row.update(updates.as_mapping())?;
                row.del_item(pin)?;
            }
        }
        run.setattr(intern!(py, "error"), message)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        native_functions!(m;
            phase_history, checkpoint_claim, checkpoint_exhausted, checkpoint_kind,
            checkpoint_wait, close_checkpoint, failed_checkpoint, original_model_response, checkpoint_matches, settled_checkpoint,
            segment_proof_error, segment_checkpoint_error, inventory_pristine, inventory_event, replay_review_call, unique_unknown_request,
        )?;
        m.add_class::<InventoryLedger>()?;
        native_functions!(m; inventory_request_allowed, inventory_freeze_error, inventory_review_valid, restore_phase_evidence)
    }
}
#[test]
fn pinned_replay_and_late_response_require_original_witnesses() {
    use serde_json::json;
    let call = &json!({"purpose":"verification","state":"completed","verification_version":1,
        "verification_response":{"id":"a"},"verification_response_digest":"good","model_identity_verified":true,
        "reconciled_response":{"id":"b"},"provider_response_digest":"bad"});
    let response = &json!({"model":"m","status":"completed"});
    let digest = &json!("good");
    assert!(!original_response(&call, &response, &&json!("m"), |_| Ok(digest)).unwrap());
    for pinned in [false, true] {
        assert_eq!(
            replay_eligible(
                &call,
                |_| Ok(&serde_json::Value::Null),
                &&json!(null),
                &&json!(1),
                pinned,
                |_| Ok(digest)
            )
            .unwrap(),
            !pinned
        );
    }
}

#[test]
fn recovery_counter_rejects_bool_and_exhausted_attempts() {
    use serde_json::json;
    let call = &json!({"purpose":"verification"});
    for (attempts, expected) in [
        (json!(2), false),
        (json!(3), true),
        (json!(false), true),
        (json!(-1), true),
    ] {
        let job = &json!({"attempts":attempts});
        assert_eq!(recovery_exhausted(&call, |_| Ok(job)).unwrap(), expected);
    }
}

#[test]
fn failed_checkpoint_requires_exact_released_original_receipt() {
    use serde_json::json;
    let result = json!({"pending_model_checkpoint":"req"});
    let id = json!("req");
    let mut call = json!({"state":"failed","gateway_receipt_state":"failed",
        "reconciled_rejection":{"state":"failed","client_request_id":"req","retry_safe":true}});
    assert!(failed_wait(&&result, &&id, &&call).unwrap());
    call["reconciled_rejection"]["unexpected"] = json!(true);
    assert!(!failed_wait(&&result, &&id, &&call).unwrap());
    call["reconciled_rejection"]
        .as_object_mut()
        .unwrap()
        .remove("unexpected");
    call["reconciled_rejection"]["retry_safe"] = json!(1);
    assert!(!failed_wait(&&result, &&id, &&call).unwrap());
    call["reconciled_rejection"]["retry_safe"] = json!(true);
    call["reconciled_rejection"]["client_request_id"] = json!("other");
    assert!(!failed_wait(&&result, &&id, &&call).unwrap());
    call["gateway_receipt_state"] = json!("completed");
    assert!(failed_wait(&&result, &&id, &&call).unwrap());
}
