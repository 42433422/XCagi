//! Codex validates a live child's parent before returning its status. XCAGI
//! additionally checks the persisted owner, tenant, Mod and original evidence.
use crate::plan::Record;

pub type Scope<R> = (R, R, R);

/// Native records use text identifiers. Only the original host can normalize
/// historical object identities, using its own exact string conversion.
pub fn scope(run: &serde_json::Value, require_tenant: bool) -> Option<Scope<&str>> {
    static BLANK: serde_json::Value = serde_json::Value::String(String::new());
    let (owner, tenant, module) = resolve_scope(&run, require_tenant, &BLANK, Ok).unwrap()?;
    Some((owner.as_str()?, tenant.as_str()?, module.as_str()?))
}

#[inline]
fn resolve_scope<R: Record>(
    run: &R,
    require_tenant: bool,
    blank: R,
    text: impl Fn(R) -> Result<R, R::Error>,
) -> Result<Option<Scope<R>>, R::Error> {
    let Some(metadata) = run.attribute("metadata")? else {
        return Ok(None);
    };
    if !metadata.dictionary()? {
        return Ok(None);
    }
    let context = metadata.field("runtime_context")?;
    let context = if context.truthy()? {
        if !context.is_object() {
            return Ok(None);
        }
        context
    } else {
        context.null()
    };
    let binding = context.field("_mod_authorization")?;
    let mut module = None;
    if binding.truthy()? {
        if !binding.is_object() {
            return Ok(None);
        }
        let id = binding.field("mod_id")?;
        if id.truthy()? {
            module = Some(text(id)?);
        }
    }
    for id in [context.field("mod_id")?, context.field("active_mod_id")?] {
        if id.truthy()? {
            let id = text(id)?;
            if !module.get_or_insert_with(|| id.clone()).same(&id)? {
                return Ok(None);
            }
        }
    }
    let normalize = |v: R| {
        if v.truthy()? {
            text(v)
        } else {
            Ok(blank.clone())
        }
    };
    let Some(user) = run.attribute("user_id")? else {
        return Ok(None);
    };
    let owner = normalize(user)?;
    let tenant = normalize(context.field("tenant_id")?)?;
    let module = module.unwrap_or(blank);
    Ok((owner.truthy()? && (!require_tenant || tenant.truthy()?))
        .then_some((owner, tenant, module)))
}

pub struct Binding<R> {
    pub parent_id: R,
    pub task: R,
    pub employee: R,
    pub contracted: bool,
}

/// A live run identifier alone cannot grant access to an archived child.
pub fn binding<R: Record>(
    parent: &R,
    meta: &R,
    child: &R,
    key: &R,
    strict: bool,
    authorized: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<Option<Binding<R>>, R::Error> {
    let Some(metadata) = child.attribute("metadata")? else {
        return Ok(None);
    };
    if !metadata.dictionary()? {
        return Ok(None);
    }
    let context = metadata.field("runtime_context")?;
    let allowed = authorized()?;
    let contracted = metadata.get("subtask_contract")?.is_some();
    let Some(child_id) = child.attribute("run_id")? else {
        return Ok(None);
    };
    if child_id.different(key)? || !allowed || !context.is_object() {
        return Ok(None);
    }
    let Some(parent_id) = parent.attribute("run_id")? else {
        return Ok(None);
    };
    let task = context.field("parent_task_id")?;
    let employee = context.field("employee_id")?;
    if context.field("parent_run_id")?.different(&parent_id)? {
        return Ok(None);
    }
    if strict && !contracted {
        let saved = meta.field("task_context")?;
        let task_id = if saved.truthy()? {
            if !saved.dictionary()? {
                return Ok(None);
            }
            saved.field("task_id")?
        } else {
            saved.null()
        };
        if task.different(&task_id)? || employee.different(&meta.field("admin_employee_id")?)? {
            return Ok(None);
        }
    }
    Ok(Some(Binding {
        parent_id,
        task,
        employee,
        contracted,
    }))
}

pub fn evidence<R: Record>(
    active: Option<(R, bool)>,
    id: &R,
    settled: bool,
    supports: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<(bool, &'static str), R::Error> {
    let inactive = (false, "unverified");
    let Some((latest, verified)) = active.filter(|(call, _)| !call.is_null()) else {
        return Ok(inactive);
    };
    let Some(current) = latest.attribute("call_id")? else {
        return Ok(inactive);
    };
    if !current.same(id)? {
        return Ok(inactive);
    }
    let proof = if verified && supports()? {
        "verified"
    } else if settled {
        "contract_checked"
    } else {
        "unverified"
    };
    Ok((true, proof))
}

pub const MAX_INLINE: usize = 16_384;

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use crate::memory_graph::object;
    use crate::schema::clone_contract;
    use crate::verification::{verification_supports_business_completion, Row};
    use pyo3::{exceptions::PyValueError, types::PyBool};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList},
    };
    type Value<'py> = Bound<'py, PyAny>;
    macro_rules! attr {
        ($obj:expr, $key:literal) => {
            $obj.getattr(intern!($obj.py(), $key))?
        };
    }

    #[pyfunction(signature=(run, *, require_tenant=true))]
    fn result_scope<'py>(
        run: &Value<'py>,
        require_tenant: bool,
    ) -> PyResult<Option<super::Scope<Value<'py>>>> {
        super::resolve_scope(
            run,
            require_tenant,
            intern!(run.py(), "").clone().into_any(),
            |id| Ok(id.str()?.into_any()),
        )
    }
    /// As in Codex completion delivery, a late live snapshot cannot replace
    /// an already captured terminal turn. Validate the full batch before publishing.
    #[pyfunction]
    fn child_receipt_updates<'py>(
        parent: &Value<'py>,
        tenant: &Value<'py>,
        previous: &Row<'py>,
        incoming: &Row<'py>,
        terminal: &Value<'py>,
    ) -> PyResult<Row<'py>> {
        use crate::context::View;
        use pyo3::exceptions::PyValueError;
        let updates = PyDict::new(parent.py());
        for (key, value) in incoming {
            let invalid =
                || PyValueError::new_err("child result does not belong to this parent run");
            let receipt = value.cast::<PyDict>().map_err(|_| invalid())?;
            if dict_field!(receipt, "parent_run_id").ne(parent)?
                || dict_field!(receipt, "tenant_id").ne(tenant)?
            {
                return Err(invalid());
            }
            if let Some(prior) = previous.get_item(&key)?.filter(|v| !v.is_none()) {
                let old = prior.cast::<PyDict>()?;
                for field in [
                    "parent_task_id",
                    "parent_run_id",
                    "tenant_id",
                    "employee_id",
                ] {
                    if prior.field(field)?.ne(value.field(field)?)? {
                        return Err(PyValueError::new_err("child result identity cannot change"));
                    }
                }
                if terminal.contains(dict_field!(old, "status"))? {
                    if !terminal.contains(dict_field!(receipt, "status"))? {
                        continue;
                    }
                    if prior.ne(&value)? {
                        return Err(PyValueError::new_err("terminal child result cannot change"));
                    }
                }
            }
            updates.set_item(key, receipt)?;
        }
        Ok(updates)
    }

    #[pyfunction]
    fn project_children<'py>(
        parent: &Value<'py>,
        read: &Value<'py>,
        scope_of: &Value<'py>,
        resolve: &Value<'py>,
        strict: bool,
        recoverable: &Value<'py>,
    ) -> PyResult<Row<'py>> {
        let py = parent.py();
        let result = PyDict::new(py);
        let meta = attr!(parent, "metadata").cast_into::<PyDict>()?;
        let Ok(children) = dict_field!(&meta, "child_results").cast_into::<PyDict>() else {
            return Ok(result);
        };
        let project = |key: &Value<'py>| -> PyResult<Option<Row<'py>>> {
            let child = read.call1((key.str()?,))?;
            if child.is_none() {
                return Ok(None);
            }
            let mut scope = py.None().into_bound(py);
            let Some(super::Binding {
                parent_id,
                task,
                employee,
                contracted,
            }) = super::binding(parent, meta.as_any(), &child, key, strict, || {
                scope = scope_of.call1((parent, &child))?;
                Ok(!scope.is_none())
            })?
            else {
                return Ok(None);
            };
            let receipt = resolve.call1((&child, contracted, &children, key))?;
            if receipt.is_none() {
                return Ok(None);
            }
            let (state, contract, work, verified): (Value<'_>, Value<'_>, bool, bool) =
                receipt.extract()?;
            let complete = state.eq(intern!(py, "completed"))?;
            let row = object!(py;
                status: &state, execution_state: &state, success: complete && (verified || !work),
                final_output: attr!(child,"final_output"), source: intern!(py,"child_run"),
                run_id: attr!(child,"run_id"), parent_run_id: parent_id, parent_task_id: task,
                tenant_id: scope.get_item(1)?, employee_id: employee,
            );
            if complete {
                row.set_item(intern!(py, "execution_receipt_verified"), true)?;
                row.set_item(intern!(py, "business_effect_verified"), verified)?;
            }
            if !contract.is_none() {
                row.set_item(intern!(py, "task_id"), attr!(contract, "task_id"))?;
                row.set_item(intern!(py, "contract_digest"), attr!(contract, "digest"))?;
            }
            if state.eq(intern!(py, "unknown"))? {
                row.set_item(intern!(py, "requires_reconciliation"), true)?;
                row.set_item(intern!(py, "retryable"), false)?;
            }
            Ok(Some(row))
        };
        // Do not allocate a denial for every valid child. Denials must never
        // expose a foreign identity, even if a historical snapshot contained it.
        for key in children.as_any().try_iter()? {
            let key = key?;
            let row = match project(&key) {
                Ok(Some(row)) => row,
                Err(e) if !e.is_instance(py, recoverable) => return Err(e),
                _ => object!(py;
                    status: intern!(py,"unknown"), execution_state: intern!(py,"unknown"),
                    success: false, final_output: PyDict::new(py), source: intern!(py,"child_run_unavailable"),
                    retryable: false, requires_reconciliation: true, parent_run_id: attr!(parent,"run_id"),
                ),
            };
            result.set_item(key, row)?;
        }
        Ok(result)
    }

    #[pyfunction]
    fn audit_evidence<'py>(
        run: &Value<'py>,
        active: &Row<'py>,
        settled: bool,
        encode: &Value<'py>,
    ) -> PyResult<Bound<'py, PyList>> {
        let py = run.py();
        let rows = PyList::empty(py);
        for call in attr!(run, "tool_calls").try_iter()? {
            let call = call?;
            let step = attr!(call, "step_id");
            let id = attr!(call, "call_id");
            let latest = active
                .get_item(&step)?
                .map(|pair| pair.extract())
                .transpose()?;
            let (current, proof) = super::evidence(latest, &id, settled, || {
                verification_supports_business_completion(&dict_field!(
                    attr!(call, "metadata").cast_into::<PyDict>()?,
                    "verification"
                ))
            })?;
            let (payload, raw, display, size): (Value<'_>, Value<'_>, Value<'_>, usize) =
                encode.call1((attr!(call, "output"),))?.extract()?;
            let inline = size <= super::MAX_INLINE;
            let row = object!(py;
                source: intern!(py,"agent_runs.tool_calls"), run_id: attr!(run,"run_id"),
                step_id: step, call_id: id, tool_id: attr!(call,"tool_id"), action: attr!(call,"action"),
                current_attempt: current, execution_status: attr!(call,"status"), verification_status: proof,
                output_sha256: raw, display_sha256: display, serialized_bytes: size, inline_complete: inline,
            );
            if inline {
                row.set_item(intern!(py, "output"), payload)?;
            }
            rows.append(row)?;
        }
        Ok(rows)
    }

    const MANUAL: &str = "manual_reconciliation_required";
    const STREAM: &str = "stream_interruption";
    fn recovery<'py>(meta: &Row<'py>) -> PyResult<Row<'py>> {
        let value = dict_field!(meta, "recovery");
        if value.is_truthy()? {
            Ok(value.cast_into()?)
        } else {
            Ok(PyDict::new(meta.py()))
        }
    }

    // Commit the same non-replayable observation to all three views. Stale
    // saves must not alias a previously committed or separately retained view.
    fn interrupt(
        meta: &Row<'_>,
        output: &Row<'_>,
        state: &Row<'_>,
        next: &Row<'_>,
        detach: bool,
    ) -> PyResult<()> {
        let snapshot = || {
            if detach {
                clone_contract(state)
            } else {
                Ok(state.clone().into_any())
            }
        };
        if detach {
            state.set_item("business_outcome", "unknown")?;
            state.set_item("replay_allowed", false)?;
        }
        meta.set_item(STREAM, state)?;
        meta.set_item("non_retryable", true)?;
        next.set_item("state", MANUAL)?;
        next.set_item(STREAM, snapshot()?)?;
        meta.set_item("recovery", next)?;
        output.set_item(STREAM, snapshot()?)
    }

    type Interruption<'py> = (Value<'py>, Row<'py>, Row<'py>);
    fn interruption_delta<'py>(
        status: &Value<'py>,
        meta: &Row<'py>,
        pending: bool,
        reason: &Value<'py>,
    ) -> PyResult<Option<Interruption<'py>>> {
        let py = meta.py();
        let existing = dict_field!(meta, "stream_interruption");
        let stopped = match status.extract::<&str>()? {
            "cancelled" | "paused" => {
                let control = dict_field!(meta, "control");
                if !control.is_truthy()? || control.call_method1("get", ("state",))?.ne(status)? {
                    return Ok(None);
                }
                true
            }
            "queued" | "planning" | "running" | "retrying" => false,
            "blocked" if existing.is_truthy()? => false,
            _ => return Ok(None),
        };
        let pending = pending
            && !(existing.is_truthy()?
                && existing
                    .call_method1("get", ("worker_pending",))?
                    .is(PyBool::new(py, false)));
        let state = object!(py; reason:reason, worker_pending:pending, business_outcome:"unknown", replay_allowed:false);
        let old = dict_field!(meta, "recovery");
        let next = match old.cast::<PyDict>() {
            Ok(d) => d.copy()?,
            Err(_) => PyDict::new(py),
        };
        let complete = dict_field!(meta, "non_retryable").is(PyBool::new(py, true))
            && dict_field!(&next, "state").eq(MANUAL)?;
        if complete && existing.eq(&state)? {
            return Ok(None);
        }
        let next_status = if stopped {
            status.clone()
        } else {
            (if pending { "running" } else { "blocked" })
                .into_pyobject(py)?
                .into_any()
        };
        Ok(Some((next_status, state, next)))
    }

    // Like Codex local/live_writer, only append to this run's existing
    // history. Reconstruct the writer's allowed changes without touching the
    // caller's metadata, final output or derived verification projections.
    #[pyfunction(signature=(before, after, kind, original=None))]
    fn run_evidence_delta<'py>(
        before: &Row<'py>,
        after: &Row<'py>,
        kind: &str,
        original: Option<usize>,
    ) -> PyResult<bool> {
        let py = before.py();
        let left = before.copy()?;
        let right = after.copy()?;
        let prior = dict_field!(&left, "events").cast_into::<PyList>()?;
        let events = dict_field!(&right, "events").cast_into::<PyList>()?;
        let n = original.unwrap_or_else(|| prior.len());
        if n > prior.len()
            || events.len() < prior.len()
            || (kind != "control" && (original.is_some() || events.len() != n + 1))
            || !events.get_slice(0, n).eq(prior.get_slice(0, n))?
        {
            return Ok(false);
        }
        left.del_item("events")?;
        right.del_item("events")?;
        let event = match kind {
            "control" if original.is_some() => {
                match dict_field!(&left, "status").extract::<&str>()? {
                    "paused" => "run.paused",
                    "cancelled" => "run.cancelled",
                    _ => return Ok(false),
                }
            }
            "audit" => {
                let meta = dict_field!(&left, "metadata")
                    .cast_into::<PyDict>()?
                    .copy()?;
                let old = match meta.get_item("stream_tool_audit")? {
                    Some(list) => list.cast_into::<PyList>()?,
                    None => PyList::empty(py),
                };
                let target = dict_field!(&right, "metadata").cast_into::<PyDict>()?;
                let rows = dict_field!(&target, "stream_tool_audit");
                let Ok(rows) = rows.cast::<PyList>() else {
                    return Ok(false);
                };
                if rows.len() != old.len() + 1 || !rows.get_slice(0, old.len()).eq(old)? {
                    return Ok(false);
                }
                meta.set_item("stream_tool_audit", rows)?;
                left.set_item("metadata", meta)?;
                "tool.receipt_observed"
            }
            "interruption" => {
                let target = dict_field!(&right, "metadata").cast_into::<PyDict>()?;
                let state = dict_field!(&target, "stream_interruption");
                let Ok(state) = state.cast::<PyDict>() else {
                    return Ok(false);
                };
                let pending = dict_field!(state, "worker_pending");
                if !pending.is_instance_of::<PyBool>()
                    || !dict_field!(state, "replay_allowed").is(PyBool::new(py, false))
                    || !dict_field!(&target, "non_retryable").is(PyBool::new(py, true))
                {
                    return Ok(false);
                }
                let meta = dict_field!(&left, "metadata")
                    .cast_into::<PyDict>()?
                    .copy()?;
                let Some((status, next_state, recovery)) = interruption_delta(
                    &dict_field!(&left, "status"),
                    &meta,
                    pending.is_truthy()?,
                    &dict_field!(state, "reason"),
                )?
                else {
                    return Ok(false);
                };
                let out = dict_field!(&left, "final_output")
                    .cast_into::<PyDict>()?
                    .copy()?;
                interrupt(&meta, &out, &next_state, &recovery, false)?;
                left.set_item("metadata", meta)?;
                left.set_item("final_output", out)?;
                left.set_item("status", status)?;
                "run.observation_interrupted"
            }
            _ => return Ok(false),
        };
        let id = dict_field!(&left, "run_id");
        for row in events.iter().skip(n) {
            let row = row.cast::<PyDict>()?;
            if dict_field!(row, "event_type").ne(event)? || dict_field!(row, "run_id").ne(&id)? {
                return Ok(false);
            }
        }
        left.eq(right)
    }
    #[pyfunction]
    fn interrupted_run<'py>(
        previous: &Value<'py>,
        pending: bool,
        reason: &Value<'py>,
        deepcopy: &Value<'py>,
    ) -> PyResult<Option<Value<'py>>> {
        let status = attr!(previous, "status");
        let meta = attr!(previous, "metadata").cast_into::<PyDict>()?;
        let Some((status, state, next)) = interruption_delta(&status, &meta, pending, reason)?
        else {
            return Ok(None);
        };
        let run = deepcopy.call1((previous,))?;
        interrupt(
            attr!(run, "metadata").cast()?,
            attr!(run, "final_output").cast()?,
            &state,
            &next,
            false,
        )?;
        run.setattr("status", status)?;
        Ok(Some(run))
    }

    // Like RolloutRecorder::record_canonical_items, preserve committed order.
    // XCAGI can also receive a late observation from a second database session.
    fn merge_stream<'py>(old: &Row<'py>, meta: &Row<'py>) -> PyResult<()> {
        let py = old.py();
        let key = intern!(py, "stream_tool_audit");
        if !old.contains(key)? && !meta.contains(key)? {
            return Ok(());
        }
        let audit = PyDict::new(py);
        for (prior, source) in [(true, old), (false, meta)] {
            if let Some(rows) = source.get_item(key)? {
                for row in rows.try_iter()? {
                    let row = row?;
                    let seq = row.get_item(intern!(py, "sequence"))?;
                    if prior {
                        audit.set_item(seq, clone_contract(&row)?)?;
                    } else {
                        if let Some(other) = audit.get_item(&seq)? {
                            if other.ne(&row)? {
                                return Err(PyValueError::new_err(
                                    "stream tool receipt sequence already has different evidence",
                                ));
                            }
                        }
                        audit.set_item(seq, row)?;
                    }
                }
            }
        }
        if !audit.is_empty() {
            let keys = audit.keys();
            keys.sort()?;
            let rows = PyList::empty(py);
            for k in keys {
                rows.append(audit.as_any().get_item(k)?)?;
            }
            meta.set_item(key, rows)?;
        }
        Ok(())
    }

    #[pyfunction]
    fn merge_run_receipts<'py>(
        run: &Value<'py>,
        previous: &Value<'py>,
        tenant: &Value<'py>,
        terminal: &Value<'py>,
        resolved: bool,
        pending: bool,
        policy: (bool, bool),
    ) -> PyResult<bool> {
        let (retry, revision) = policy;
        let py = run.py();
        let old = attr!(previous, "metadata").cast_into::<PyDict>()?;
        let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
        let output = attr!(run, "final_output").cast_into::<PyDict>()?;
        let locked = dict_field!(&old, "non_retryable").is_truthy()?;
        let retain = !(resolved || pending);
        if retain && !revision && locked {
            meta.set_item("non_retryable", true)?;
        }
        let prior = dict_field!(&old, "stream_interruption");
        let interrupted = prior.is_truthy()?;
        let mut manual = false;
        if interrupted || old.contains("recovery")? || meta.contains("recovery")? {
            let original = recovery(&old)?;
            manual = dict_field!(&original, "state").eq(MANUAL)?;
            let next = if retain && !original.is_empty() {
                clone_contract(&original)?.cast_into::<PyDict>()?
            } else {
                PyDict::new(py)
            };
            next.update(recovery(&meta)?.as_mapping())?;
            if manual && !resolved {
                next.set_item("state", MANUAL)?;
            }
            if interrupted {
                let incoming = dict_field!(&meta, "stream_interruption");
                let finish = prior
                    .call_method1("get", ("worker_pending",))?
                    .is_truthy()?
                    && incoming.is_truthy()?;
                let state = clone_contract(if finish { &incoming } else { &prior })?;
                interrupt(&meta, &output, state.cast()?, &next, true)?;
            } else if !next.is_empty() {
                meta.set_item("recovery", &next)?;
            }
        }
        merge_stream(&old, &meta)?;
        if let Some(receipt) = attr!(previous, "final_output")
            .cast::<PyDict>()?
            .get_item("receipt")?
        {
            if !output.contains("receipt")? {
                output.set_item("receipt", clone_contract(&receipt)?)?;
            }
        }
        let original = dict_field!(&old, "child_results");
        let incoming = dict_field!(&meta, "child_results");
        if original.is_truthy()? || incoming.is_truthy()? {
            let original = if original.is_truthy()? {
                original.cast_into::<PyDict>()?
            } else {
                PyDict::new(py)
            };
            let updates = if incoming.is_truthy()? {
                child_receipt_updates(
                    &attr!(run, "run_id"),
                    tenant,
                    &original,
                    incoming.cast()?,
                    terminal,
                )?
            } else {
                PyDict::new(py)
            };
            if !original.is_empty() && !updates.is_empty() {
                let merged = original.copy()?;
                merged.update(updates.as_mapping())?;
                let memo = PyDict::new(py);
                memo.set_item(original.as_ptr() as usize, &merged)?;
                let copy = py.import("copy")?.getattr("deepcopy")?;
                for (key, value) in original {
                    if !updates.contains(&key)? {
                        merged.set_item(key, copy.call1((value, &memo))?)?;
                    }
                }
                meta.set_item("child_results", merged)?;
            } else if !updates.is_empty() {
                meta.set_item("child_results", updates)?;
            } else if !original.is_empty() {
                meta.set_item("child_results", clone_contract(&original)?)?;
            }
        }
        if !retry && terminal.contains(attr!(previous, "status"))? {
            if let Some(control) = old.get_item("control")? {
                meta.set_item("control", clone_contract(&control)?)?;
            }
        }
        Ok(locked || manual || interrupted)
    }

    // Like Codex state/runtime/threads::apply_rollout_items, merge into the
    // committed history before projecting its state. A stale caller cannot
    // replace a closed outcome or reopen a blocked side effect.
    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (run, previous, tenant, terminal, latest, preview, restore, deepcopy, project, *, retry, revision, para, reconciled, pending, verified, checkpoint))]
    fn commit_run_history<'py>(
        run: &Value<'py>,
        previous: &Value<'py>,
        tenant: &Value<'py>,
        terminal: &Value<'py>,
        latest: &Row<'py>,
        preview: &Value<'py>,
        restore: &Value<'py>,
        deepcopy: &Value<'py>,
        project: &Value<'py>,
        retry: bool,
        revision: bool,
        para: bool,
        reconciled: bool,
        pending: bool,
        verified: bool,
        checkpoint: bool,
    ) -> PyResult<Option<&'static str>> {
        use crate::task::{adapted_task_transition, task_state};
        let locked = merge_run_receipts(
            run,
            previous,
            tenant,
            terminal,
            para || reconciled,
            pending,
            (retry, revision),
        )?;
        crate::record::merge_actions(previous, run, latest, revision, para, preview, restore)?;
        let events = crate::history::merge_run_events(
            attr!(previous, "events").cast()?,
            attr!(run, "events").cast()?,
            deepcopy,
        )?;
        run.setattr("events", events)?;
        let old = attr!(previous, "status");
        let current = attr!(run, "status");
        let source = old.extract::<&str>()?;
        let status = current.extract::<&str>()?;
        let closed = terminal.contains(&old)? || source == "unknown";
        let reopening = matches!(source, "paused" | "blocked")
            && matches!(status, "queued" | "planning" | "running" | "retrying");
        if !(retry || reconciled || revision)
            && ((closed && source != status) || (reopening && locked))
        {
            run.setattr("status", &old)?;
            run.setattr("error", attr!(previous, "error"))?;
            let output = attr!(run, "final_output").cast::<PyDict>()?.copy()?;
            output.update(
                clone_contract(&attr!(previous, "final_output"))?
                    .cast::<PyDict>()?
                    .as_mapping(),
            )?;
            run.setattr("final_output", output)?;
        }
        if attr!(run, "status").eq("cancelled")? {
            let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
            if dict_field!(&meta, "non_retryable").is_truthy()?
                || dict_field!(recovery(&meta)?, "state").eq(MANUAL)?
            {
                run.setattr("error", "任务已停止继续执行；已有调用结果仍需人工核对")?;
            }
        }
        for call in attr!(run, "tool_calls").try_iter()? {
            let call = call?;
            if dict_field!(
                attr!(call, "metadata").cast_into::<PyDict>()?,
                "verification_contract"
            )
            .is_truthy()?
            {
                project.call1((run,))?;
                break;
            }
        }
        let final_status = attr!(run, "status");
        let target = final_status.extract::<&str>()?;
        if checkpoint {
            if task_state("agent", source) != Some("running") || target != "queued" {
                return Ok(Some("checkpoint"));
            }
        } else if !(verified
            || pending && source == "blocked" && task_state("agent", target) == Some("succeeded"))
            && adapted_task_transition("agent", source, target, retry || revision) != Some(true)
        {
            return Ok(Some("transition"));
        }
        Ok(None)
    }

    native_functions!(pub(crate) register;
        result_scope, child_receipt_updates, project_children, audit_evidence, interrupted_run, merge_run_receipts, run_evidence_delta, commit_run_history,
    );
}

#[test]
fn foreign_binding_and_stale_attempt_are_denied() {
    use serde_json::json;
    let run = json!({"user_id":"u","metadata":{"runtime_context":{"tenant_id":"org","_mod_authorization":{"mod_id":"m"},"active_mod_id":"other"}}});
    assert!(scope(&run, true).is_none());
    let valid =
        json!({"user_id":"u","metadata":{"runtime_context":{"tenant_id":"org","mod_id":"m"}}});
    assert_eq!(scope(&valid, true), Some(("u", "org", "m")));
    let legacy = json!({"user_id":"u","metadata":{}});
    assert_eq!(scope(&legacy, false), Some(("u", "", "")));
    assert!(scope(&legacy, true).is_none());
    let parent = json!({"run_id":"p"});
    let child = json!({"run_id":"c","metadata":{"runtime_context":{"parent_run_id":"foreign"}}});
    assert!(
        binding(&&parent, &&json!({}), &&child, &&json!("c"), false, || Ok(
            true
        ))
        .unwrap()
        .is_none()
    );
    let latest = json!({"call_id":"new"});
    assert_eq!(
        evidence(Some((&latest, true)), &&json!("old"), true, || panic!()).unwrap(),
        (false, "unverified")
    );
}
