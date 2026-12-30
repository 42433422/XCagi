//! As with Codex select_input_compaction, a superseded inventory cannot
//! replace an ineligible goal review. Only the host can fence its generation.
use crate::{
    dimensions::RunData,
    outcomes::Receipt,
    plan::{required, Record},
};
use std::collections::BTreeSet;

// Malformed unhashable control states must still fail in the host.
fn one_of<V: Receipt>(value: &V, choices: &[&str]) -> Result<bool, V::Error> {
    value.hash_check()?;
    Ok(value.string().is_some_and(|s| choices.contains(&s)))
}

/// A stored callback supersedes the synchronous deadline, even when stale.
/// Never treat another employee's child as proof of a live delivery.
pub fn delivery<V: Receipt + Record>(
    payload: &V,
    before: impl FnOnce(V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    let meta = payload.field("metadata")?;
    if !meta.truthy()?
        || !meta.dictionary()?
        || !meta.marked("admin_employee_key")?
        || !meta.marked("non_retryable")?
    {
        return Ok(false);
    }
    let request = meta.field("task_request")?;
    if !request.field("tool_id")?.equals("employee")?
        || !request.field("action")?.equals("execute")?
    {
        return Ok(false);
    }
    let output = payload.field("final_output")?;
    if output.truthy()? && !output.dictionary()? {
        return Ok(false);
    }
    let receipt = output.field("admin_employee_receipt")?;
    if receipt.is_object() {
        let child = meta.field("admin_employee_child_run_id")?;
        return Ok(child.truthy()? && receipt.field("agent_run_id")?.same(&child)?);
    }
    before(meta.field("admin_employee_receipt_deadline")?)
}

/// Like Codex's live shutdown versus persisted spawn-edge closure, a stopped
/// coordinator may still own its original child. Hydrate only unleased waits.
pub fn parked<V: Receipt + Record>(
    queue: &V,
    load: impl FnOnce() -> Result<(V, V), V::Error>,
    allowed: impl FnOnce(&V) -> Result<bool, V::Error>,
    validate: impl FnOnce(V, V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    let waits = ["waiting_approval", "waiting_input", "waiting_auth"];
    if queue.is_null()
        || !one_of(&required!(queue, "state"), &waits)?
        || required!(queue, "lease_owner").truthy()?
        || required!(queue, "lease_expires_at").truthy()?
        || required!(queue, "heartbeat_at").truthy()?
        || required!(queue, "finished_at").truthy()?
        || required!(queue, "last_error_code").equals("needs_verification")?
    {
        return Ok(false);
    }
    let (run, task) = load()?;
    for (record, field) in [(&run, "run_id"), (&run, "user_id"), (&task, "task_id")] {
        if required!(queue, field).different(&required!(record, field))? {
            return Ok(false);
        }
    }
    let stored = required!(queue, "tenant_id");
    let tenant = required!(task, "tenant_id");
    let same_tenant =
        (stored.truthy()? && stored.same(&tenant)?) || (!stored.truthy()? && tenant.equals("")?);
    if !same_tenant || !required!(run, "intent").equals("xiaox.runtime")? || !allowed(&run)? {
        return Ok(false);
    }
    let meta = required!(run, "metadata");
    let runtime = meta.field("xiaox_runtime")?;
    let result = required!(run, "final_output").field("xiaox_result")?;
    let recovery = meta.field("recovery")?;
    let live = ["running", "waiting_user"];
    let exits = ["running", "waiting_user", "continuation_pending"];
    if !runtime.no("coordinator_active")?
        || meta.marked("non_retryable")?
        || (recovery.truthy()? && !recovery.dictionary()?)
        || recovery.field("state")?.string() == Some("manual_reconciliation_required")
        || (result.truthy()? && !result.dictionary()?)
        || result.marked("reconciliation_required")?
        || !one_of(&result.field("execution_state")?, &live)?
        || !one_of(&result.field("exit_status")?, &exits)?
    {
        return Ok(false);
    }
    validate(run, runtime)
}

/// Pass the nonempty review object, if present, and the inventory snapshot.
/// Discovery needs only the newest checkpoint. A restart also requires
/// the same coordinator generation and a queue or synchronous grant.
pub fn checkpoint<V: Receipt + Record>(
    metadata: &V,
    review: Option<V>,
    inventory: Option<V>,
    now: Option<f64>,
    dispatchable: Option<bool>,
    expires: impl FnOnce(V) -> f64,
) -> Result<bool, V::Error> {
    let reviewing = review.is_some();
    let Some(row) = review.or(inventory) else {
        return Ok(false);
    };
    let states: &[&str] = if reviewing {
        &["running", "pending", "needs_work", "verified", "blocked"]
    } else {
        &["running", "frozen"]
    };
    if !one_of(&row.field("state")?, states)? {
        return Ok(false);
    }
    let Some(now) = now else { return Ok(true) };
    let runtime = metadata.field("xiaox_runtime")?;
    if metadata.field("runtime_type")?.string() != Some("xiaox")
        || !runtime.marked("coordinator_active")?
        || row
            .field("generation")?
            .different(&runtime.field("generation")?)?
    {
        return Ok(false);
    }
    match dispatchable {
        Some(bound) => Ok(bound),
        None => Ok(expires(runtime.field("expires_at")?) > now),
    }
}

/// Completed intermediate runs only prove ancestry. A live stop command
/// or an outstanding manual reconciliation still bars the handoff.
pub fn handoff<V: Receipt + Record>(
    run: &V,
    command: &V,
    ancestor: bool,
    live: impl FnOnce(V) -> Result<bool, V::Error>,
    lookup: impl Fn(V, &'static str) -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    if !ancestor && !live(required!(run, "status"))? {
        return Ok(false);
    }
    let meta = required!(run, "metadata");
    if !meta.dictionary()? || meta.marked("non_retryable")? {
        return Ok(false);
    }
    for (key, field) in [
        ("control", "state"),
        ("xiaox_runtime", "close_reason"),
        ("recovery", "state"),
    ] {
        let Some(section) = meta.get(key)? else {
            continue;
        };
        if !section.truthy()? {
            continue;
        }
        let value = lookup(section, field)?;
        let stop = if key == "recovery" {
            value.equals("manual_reconciliation_required")?
        } else {
            one_of(&value, &["paused", "cancelled"])?
        };
        if stop {
            return Ok(false);
        }
    }
    Ok(!crate::lifecycle::active_control(command)?)
}

/// Resume only through a consistent chain of registered owners, as in Codex
/// agent/control/spawn.rs. A finished middle link can establish ancestry but
/// cannot admit the interrupted run or authorize a terminal active task.
pub struct Ownership<V> {
    pub task_id: V,
    pub target: V,
    pub allow_parked: bool,
}

impl<V: Receipt + Record> Ownership<V> {
    #[allow(clippy::too_many_arguments)]
    pub fn check(
        &self,
        mut child: V,
        command: impl Fn(&V) -> Result<V, V::Error>,
        declared: impl Fn(V) -> Result<bool, V::Error>,
        effects: impl Fn(&V) -> Result<bool, V::Error>,
        lock: impl FnOnce() -> Result<V, V::Error>,
        task: impl FnOnce(&V) -> Result<V, V::Error>,
        context: impl Fn(&V) -> Result<V, V::Error>,
        parent: impl Fn(&V, &V) -> Result<V, V::Error>,
        lookup: impl Fn(V, &'static str) -> Result<V, V::Error>,
    ) -> Result<bool, V::Error> {
        let live = |status: V| {
            Ok(one_of(
                &status,
                &["planning", "queued", "running", "retrying", "waiting_user"],
            )? || (self.allow_parked && status.equals("blocked")?))
        };
        let mut seen = BTreeSet::new();
        for depth in 0..16 {
            let id = required!(child, "run_id");
            let Some(key) = id.string() else {
                return Ok(false);
            };
            let latest = command(&id)?;
            let target = id.same(&self.target)?;
            let ancestor = depth != 0
                && !target
                && required!(child, "status").equals("completed")?
                && declared(required!(child, "metadata"))?
                && required!(child, "steps")
                    .every(|step| one_of(&required!(step, "status"), &["completed", "skipped"]))?
                && !effects(&child)?;
            if !seen.insert(key.to_owned()) || !handoff(&child, &latest, ancestor, live, &lookup)? {
                return Ok(false);
            }
            if target {
                let current = lock()?;
                return Ok(!current.is_null()
                    && required!(current, "active_run_id").same(&id)?
                    && required!(current, "attempt")
                        .same(&required!(task(&child)?, "attempt"))?
                    && live(required!(current, "status"))?);
            }
            let runtime = required!(child, "metadata").field("runtime_context")?;
            let stored = context(&child)?;
            let owner = runtime.field("parent_run_id")?;
            if !owner.is_string()
                || !owner.truthy()?
                || stored.field("parent_run_id")?.different(&owner)?
                || stored.field("task_id")?.different(&self.task_id)?
                || runtime.field("task_id")?.different(&self.task_id)?
                || runtime.field("parent_task_id")?.different(&self.task_id)?
            {
                return Ok(false);
            }
            child = parent(&child, &owner)?;
            if child.is_null() || required!(child, "run_id").different(&owner)? {
                return Ok(false);
            }
        }
        Ok(false)
    }
}

/// A queued grant is usable after restart only before the first tool call.
/// A workspace claim binds the entire durable plan instead of a grant row.
pub fn approval<V: RunData>(
    run: &V,
    digest: impl FnOnce(&V) -> Result<V, V::Error>,
    restore: impl FnOnce(V) -> Result<V, V::Error>,
    fingerprint: impl FnOnce(V) -> Result<V, V::Error>,
    consumed: impl FnOnce(V) -> Result<V, V::Error>,
) -> Result<Option<V>, V::Error> {
    let meta = run.attr("metadata")?;
    let dispatch = meta.field("dispatch")?;
    let receipt = meta.field("approval_receipt")?;
    if !dispatch.is_object() || !receipt.is_object() {
        return Ok(None);
    }
    let id = dispatch.field("approved_step_id")?;
    for step in run.attr("steps")?.entries()? {
        let step = step?;
        if !step.attr("step_id")?.same(&id)? {
            continue;
        }
        if !step.attr("status")?.equals("pending")?
            || step.attr("output")?.truthy()?
            || step.attr("started_at")?.truthy()?
            || step.attr("attempt_count")?.truthy()?
        {
            return Ok(None);
        }
        for call in run.attr("tool_calls")?.entries()? {
            if call?.attr("step_id")?.same(&id)? {
                return Ok(None);
            }
        }
        let tool = step.attr("tool_id")?;
        let action = step.attr("action")?;
        if !receipt.field("step_id")?.same(&id)?
            || !receipt.field("tool_id")?.same(&tool)?
            || !receipt.field("action")?.same(&action)?
            || receipt.field("params_sha256")?.different(&digest(&step)?)?
        {
            return Ok(None);
        }
        let valid = if receipt.field("queue_approval")?.equals("workspace_claim")? {
            let plan = restore(meta.field("plan")?)?;
            receipt.marked("approval_request_id")?
                && receipt.marked("approved_by")?
                && tool.equals("elt_import")?
                && action.equals("execute")?
                && !plan.is_null()
                && plan.attr("metadata")?.yes("durable_elt_batch")?
                && receipt.field("plan_sha256")?.same(&fingerprint(plan)?)?
        } else {
            let grant = receipt.field("grant_id")?;
            if !grant.is_string()
                || !grant.truthy()?
                || receipt
                    .field("approved_by")?
                    .different(&run.attr("user_id")?)?
            {
                return Ok(None);
            }
            let row = consumed(grant)?;
            row.truthy()?
                && row.attr("run_id")?.same(&run.attr("run_id")?)?
                && row.attr("step_id")?.same(&id)?
        };
        return Ok(valid.then_some(id));
    }
    Ok(None)
}

pub type Interruption = (&'static str, Option<Vec<String>>);
/// Both the recorded step and the current registration must attest
/// idempotence. Hold every uncertain effect in deterministic order.
pub fn interruption<V: Receipt + Record>(
    metadata: &V,
    steps: impl IntoIterator<Item = Result<V, V::Error>>,
    effects: Vec<String>,
    tool_spec: impl Fn(V, V) -> Result<V, V::Error>,
    step_id: impl Fn(&V) -> Result<String, V::Error>,
) -> Result<Interruption, V::Error> {
    let mut uncertain: BTreeSet<_> = effects.into_iter().collect();
    for step in steps {
        let step = step?;
        if let Some(status) = step.attribute("status")? {
            if !status.equals("running")? {
                continue;
            }
            if let (Some(tool), Some(action)) =
                (step.attribute("tool_id")?, step.attribute("action")?)
            {
                let spec = tool_spec(tool, action)?;
                let safe = |v: &V| {
                    v.attribute("idempotent")?
                        .map_or(Ok(false), |value| value.truthy())
                };
                if safe(&step)? && !spec.is_null() && safe(&spec)? {
                    continue;
                }
            }
        }
        uncertain.insert(step_id(&step)?);
    }
    let legacy = ["legacy_planner_run", "legacy_planner_run_with_tools"];
    if !uncertain.is_empty() || one_of(&metadata.field("trace_mode")?, &legacy)? {
        return Ok(("unknown", Some(uncertain.into_iter().collect())));
    }
    Ok((
        if metadata.marked("non_retryable")? {
            "unknown"
        } else {
            "failed"
        },
        None,
    ))
}

/// A Codex wait outcome is only a wake-up. Only an exact provisional parent
/// with settled model requests may release its original verified writes.
pub fn provisional<V: crate::surface::Source>(
    meta: &V,
    status: &V,
    exit: &V,
    unsettled: impl FnOnce(V) -> Result<bool, V::Error>,
) -> Result<bool, V::Error> {
    Ok(crate::manifest::manual(meta)?
        && meta.field("recovery")?.size()? == 1
        && meta.yes("non_retryable")?
        && one_of(status, &["running", "waiting_user", "unknown"])?
        && !meta.marked("stream_interruption")?
        && !unsettled(meta.field("xiaox_runtime")?)?
        && one_of(exit, &["waiting_user", "running"])?)
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use crate::verification::{child, Row};
    use pyo3::prelude::*;
    type Value<'py> = Bound<'py, PyAny>;
    use crate::{context::View, goal_admission::CheckpointFields};
    const PROJECTION_STATES: &[&str] = &["waiting_user", "running", "unknown", "blocked"];

    #[pyfunction]
    fn receipt_projection_allowed(run: &Value<'_>, readable: &Value<'_>) -> PyResult<bool> {
        let meta = run.getattr("metadata")?;
        let runtime = meta.read("xiaox_runtime")?;
        let queued = meta.read("_xiaox_queued_request")?;
        Ok(meta.read("runtime_type")?.eq("xiaox")?
            && super::one_of(&run.getattr("status")?, PROJECTION_STATES)?
            && meta.read("runtime_goal_contract")?.is_truthy()?
            && readable.call1((run,))?.is_truthy()?
            && runtime.optional("calls")?.is_truthy()?
            && !runtime.read("coordinator_active")?.is_truthy()?
            && runtime.read("revoked")?.is_true()
            && !super::one_of(&runtime.read("close_reason")?, &["cancelled", "paused"])?
            && !crate::request::model_unsettled(runtime.cast()?, false)?
            && queued.optional("state")?.ne("queued")?)
    }

    fn prior_receipts<'py>(result: &Value<'py>) -> PyResult<Row<'py>> {
        let prior = pyo3::types::PyDict::new(result.py());
        let originals = result.optional("business_receipts")?;
        if originals.is_truthy()? {
            for row in originals.try_iter()? {
                let row = row?;
                prior.set_item(row.read("call_id")?.str()?, &row)?;
            }
        }
        Ok(prior)
    }

    // As in Codex wait_agent, a wake-up alone does not prove completion.
    // Re-check every receipt, then require a pending parent or a changed original call.
    #[pyfunction]
    fn receipt_continuation<'py>(
        run: &Value<'py>,
        rows: &Bound<'py, pyo3::types::PyList>,
        verified: &Value<'py>,
        steps: &Value<'py>,
        rejected: &Value<'py>,
    ) -> PyResult<bool> {
        use crate::{
            agent_turn::{ACTIVE, WAITING},
            runtime_receipts::{receipt_agreement, settled_receipt},
        };
        if rows.is_empty() {
            return Ok(false);
        }
        for row in rows.iter() {
            if !verified.call1((&row,))?.is_truthy()?
                && !settled_receipt(row.cast()?, steps, rejected, true)?
            {
                return Ok(false);
            }
        }
        let result = run.getattr("final_output")?.read("xiaox_result")?;
        if result.optional("exit_status")?.eq("continuation_pending")? {
            return Ok(true);
        }
        let prior = prior_receipts(&result)?;
        for row in rows.iter() {
            if let Some(old) = prior.get_item(row.read("call_id")?.str()?)? {
                let old = old.cast()?;
                if let Some(receipt) = child(old, "receipt")? {
                    let state = receipt_agreement(old, &receipt, false, Some(steps))?;
                    if state
                        .as_ref()
                        .and_then(View::string)
                        .is_some_and(|s| ACTIVE.contains(&s) || WAITING.contains(&s))
                    {
                        return Ok(true);
                    }
                }
            }
        }
        Ok(false)
    }

    #[pyfunction]
    fn recovered_writes<'py>(
        run: &Value<'py>,
        rows: &Bound<'py, pyo3::types::PyList>,
        verified: &Value<'py>,
    ) -> PyResult<Vec<Value<'py>>> {
        let meta = run.getattr("metadata")?;
        let result = run.getattr("final_output")?.field("xiaox_result")?;
        let prior = prior_receipts(&result)?;
        let mut writes = Vec::new();
        for row in rows.iter() {
            if row.field("read_only")?.is_true() {
                continue;
            }
            if let Some(old) = prior.get_item(row.get_item("call_id")?.str()?)? {
                if super::one_of(
                    &old.optional("state")?,
                    &["waiting_user", "waiting_approval", "running"],
                )? {
                    writes.push(row);
                }
            }
        }
        if !super::provisional(
            &meta,
            &run.getattr("status")?,
            &result.optional("exit_status")?,
            |runtime| crate::request::model_unsettled(runtime.cast()?, false),
        )? {
            return Ok(vec![]);
        }
        let requests = meta.field("runtime_requests")?;
        if requests.is_truthy()? {
            for request in requests.call_method0("values")?.try_iter()? {
                if request?
                    .read("result")?
                    .optional("execution_state")?
                    .eq("unknown")?
                {
                    return Ok(vec![]);
                }
            }
        }
        if !writes.is_empty() {
            for row in rows.iter() {
                if !verified.call1((row,))?.is_truthy()? {
                    return Ok(vec![]);
                }
            }
        }
        Ok(writes)
    }
    #[pyfunction]
    fn stale_delivery(payload: &Value<'_>, now: &Value<'_>, parse: &Value<'_>) -> PyResult<bool> {
        super::delivery(payload, |raw| {
            let deadline = parse.call1((raw,))?;
            Ok(!deadline.is_none() && now.lt(deadline)?)
        })
    }
    #[pyfunction]
    fn stale_parked<'py>(
        queue: &Value<'py>,
        load: &Value<'py>,
        allowed: &Value<'py>,
        validate: &Value<'py>,
    ) -> PyResult<bool> {
        super::parked(
            queue,
            || load.call0()?.extract(),
            |run| allowed.call1((run,))?.is_truthy(),
            |run, runtime| validate.call1((run, runtime))?.extract(),
        )
    }
    #[pyfunction(signature=(metadata,job,inventory,*,now=None,dispatchable=None))]
    fn stale_checkpoint(
        metadata: &Row<'_>,
        job: &str,
        inventory: &str,
        now: Option<f64>,
        dispatchable: Option<bool>,
    ) -> PyResult<bool> {
        super::checkpoint(
            metadata.as_any(),
            child(metadata, job)?
                .filter(|v| !v.is_empty())
                .map(Bound::into_any),
            child(metadata, inventory)?.map(Bound::into_any),
            now,
            dispatchable,
            |expires| expires.extract().unwrap_or(0.0),
        )
    }
    // Codex load_suspended_child checks each persisted parent edge on resume.
    // XCAGI also pins the employee receipt, workspace and all three grants.
    #[pyfunction]
    fn stale_handoff_link<'py>(
        parent: &Value<'py>,
        child: &Value<'py>,
        contract: &Value<'py>,
        recovery: Option<(Value<'py>, Value<'py>, bool)>,
    ) -> PyResult<bool> {
        let meta = parent.getattr("metadata")?;
        let links = meta.read("child_results")?;
        if !links.is_object() && (recovery.is_none() || !links.is_truthy()?) {
            return Ok(false);
        }
        let receipt = links.call_method1("get", (child.getattr("run_id")?,))?;
        let origin = meta.read("runtime_context")?;
        let runtime = child.getattr("metadata")?.read("runtime_context")?;
        let parent_id = parent.getattr("run_id")?;
        let changed = |key| runtime.field(key)?.ne(origin.field(key)?);
        if !receipt.is_object()
            || receipt.field("parent_run_id")?.ne(&parent_id)?
            || !crate::subtasks::authority(&runtime, &origin, false)?
            || changed("workspace_id")?
            || changed("workspace_path")?
        {
            return Ok(false);
        }
        if let Some((task, scope, strict)) = recovery {
            // A frozen child can name its root even when the root itself omitted it.
            let root = origin.field("root_run_id")?;
            let expected = if root.is_truthy()? { root } else { parent_id };
            let actual = runtime.field("root_run_id")?;
            let employee = runtime.field("employee_id")?;
            if !employee.is_truthy()?
                || (actual.is_truthy()? && actual.str()?.as_any().ne(expected.str()?)?)
                || changed("user_id")?
                || receipt.field("employee_id")?.ne(employee)?
                || receipt.field("parent_task_id")?.ne(task)?
                || receipt.field("user_id")?.ne(scope.get_item(0)?)?
                || receipt.field("tenant_id")?.ne(scope.get_item(1)?)?
                || receipt.field("mod_id")?.ne(scope.get_item(2)?)?
            {
                return Ok(false);
            }
            if !strict {
                return Ok(true);
            }
        }
        let frozen = contract.call1((parent, child))?;
        let matches = |key, attr: &'static str| receipt.field(key)?.eq(frozen.getattr(attr)?);
        Ok(!frozen.is_none()
            && frozen.getattr("relation")?.eq("handoff")?
            && matches("contract_digest", "digest")?
            && matches("user_id", "owner_id")?
            && matches("parent_task_id", "parent_task_id")?
            && matches("task_id", "task_id")?
            && matches("employee_id", "employee_id")?
            && matches("tenant_id", "tenant_id")?
            && matches("mod_id", "mod_id")?)
    }

    #[pyfunction]
    fn stale_handoff(
        run: &Value<'_>,
        command: &Value<'_>,
        live: &Value<'_>,
        ancestor: bool,
    ) -> PyResult<bool> {
        super::handoff(
            run,
            command,
            ancestor,
            |status| live.contains(status),
            |item, key| item.call_method1("get", (key,)),
        )
    }
    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    fn stale_ownership<'py>(
        child: Value<'py>,
        task_id: Value<'py>,
        target: Value<'py>,
        allow_parked: bool,
        command: &Value<'py>,
        declared: &Value<'py>,
        effects: &Value<'py>,
        lock: &Value<'py>,
        task: &Value<'py>,
        context: &Value<'py>,
        parent: &Value<'py>,
    ) -> PyResult<bool> {
        super::Ownership {
            task_id,
            target,
            allow_parked,
        }
        .check(
            child,
            |id| command.call1((id,)),
            |meta| declared.call1((meta,))?.is_truthy(),
            |run| effects.call1((run,))?.is_truthy(),
            || lock.call0(),
            |run| task.call1((run,)),
            |run| context.call1((run,)),
            |run, owner| parent.call1((run, owner)),
            |item, key| item.call_method1("get", (key,)),
        )
    }
    #[pyfunction]
    fn stale_approval<'py>(
        run: &Value<'py>,
        digest: &Value<'py>,
        restore: &Value<'py>,
        fingerprint: &Value<'py>,
        consumed: &Value<'py>,
    ) -> PyResult<String> {
        match super::approval(
            run,
            |v| digest.call1((v,)),
            |v| restore.call1((v,)),
            |v| fingerprint.call1((v,)),
            |v| consumed.call1((v,)),
        )? {
            Some(id) => id.str()?.extract(),
            None => Ok(String::new()),
        }
    }
    #[pyfunction]
    fn stale_interruption(
        metadata: &Row<'_>,
        steps: &Value<'_>,
        effects: Vec<String>,
        tool_spec: &Value<'_>,
    ) -> PyResult<super::Interruption> {
        super::interruption(
            metadata.as_any(),
            steps.try_iter()?,
            effects,
            |tool, action| tool_spec.call1((tool, action)),
            |step| step.getattr("step_id")?.extract(),
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add(
            "PROJECTION_STATES",
            pyo3::types::PyFrozenSet::new(m.py(), PROJECTION_STATES)?,
        )?;
        native_functions!(m;
            receipt_projection_allowed, receipt_continuation, recovered_writes, stale_delivery,
            stale_parked, stale_checkpoint, stale_handoff, stale_handoff_link, stale_ownership, stale_approval,
            stale_interruption,
        )
    }
}

#[test]
fn stale_review_does_not_revive_old_inventory() {
    use serde_json::json;
    let meta = &json!({
        "runtime_type":"xiaox",
        "xiaox_runtime":{"generation":3,"coordinator_active":true,"expires_at":10}
    });
    let inventory = json!({"state":"frozen","generation":3});
    let review = json!({"state":"pending","generation":2});
    let claimed = |r, queue| {
        checkpoint(&meta, r, Some(&inventory), Some(10.), queue, |t| {
            t.as_f64().unwrap()
        })
        .unwrap()
    };
    assert!(!claimed(Some(&review), Some(true)));
    assert!(!claimed(None, None));
    assert!(claimed(None, Some(true)));
}

#[test]
fn recovery_locks_only_the_original_active_attempt() {
    use serde_json::json;
    use std::cell::Cell;

    let child = json!({"run_id":"child","status":"running","metadata":{"runtime_context":{
        "parent_run_id":"p","parent_task_id":"t","task_id":"t"
    }}});
    let context = &child["metadata"]["runtime_context"];
    let check = |owner: &str, attempt, parked, state: &str| {
        let parent = json!({"run_id":owner,"status":state,"metadata":{},"attempt":3});
        let task = json!({"active_run_id":"p","attempt":attempt,"status":state});
        let locked = Cell::new(false);
        let allowed = Ownership {
            task_id: &context["task_id"],
            target: &task["active_run_id"],
            allow_parked: parked,
        }
        .check(
            &child,
            |_| Ok(&serde_json::Value::Null),
            |_| unreachable!(),
            |_| unreachable!(),
            || {
                locked.set(true);
                Ok(&task)
            },
            |v| Ok(*v),
            |_| Ok(context),
            |_, id| {
                assert_eq!(*id, "p");
                Ok(&parent)
            },
            |_, _| unreachable!(),
        )
        .unwrap();
        (allowed, locked.get())
    };
    assert_eq!(check("p", 3, false, "waiting_user"), (true, true));
    assert_eq!(check("other", 3, false, "running"), (false, false));
    assert_eq!(check("p", 4, false, "waiting_user"), (false, true));
    assert_eq!(check("p", 3, false, "blocked"), (false, false));
    assert_eq!(check("p", 3, true, "blocked"), (true, true));
}

#[test]
fn restart_approval_requires_original_unsubmitted_step() {
    use serde_json::{json, Value};
    let mut run = json!({
        "run_id":"r","user_id":"u",
        "steps":[{"step_id":"s","status":"pending","tool_id":"elt_import","action":"execute"}],
        "tool_calls":[],
        "metadata":{"dispatch":{"approved_step_id":"s"},"approval_receipt":{
            "step_id":"s","tool_id":"elt_import","action":"execute","params_sha256":"exact",
            "grant_id":"g","approved_by":"u"
        }}
    });
    let approved = |run: &Value, owner: &str| {
        let row = json!({"step_id":"s","run_id":owner});
        let digest = json!("exact");
        approval(
            &run,
            |_| Ok(&digest),
            |_| unreachable!(),
            |_| unreachable!(),
            |grant| {
                assert_eq!(grant, "g");
                Ok(&row)
            },
        )
        .unwrap()
        .is_some()
    };
    assert!(approved(&run, "r"));
    assert!(!approved(&run, "another"));
    run["tool_calls"] = json!([{"step_id":"s"}]);
    assert!(!approved(&run, "r"));
    run["tool_calls"] = json!([]);
    run["metadata"]["approval_receipt"]["params_sha256"] = json!("stale");
    assert!(!approved(&run, "r"));
}
