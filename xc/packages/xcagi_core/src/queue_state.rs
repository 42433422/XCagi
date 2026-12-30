//! As with Codex AgentExecutionGuard, releasing a worker is separate from
//! completing its task. The host publishes the resulting patch under CAS.
use crate::{
    queue::{queue_settle, VERIFY},
    task::{task_state, TERMINAL},
};

/// A fresh approval submission may park the original queued item, never
/// resume another gate, replace an approver or take a worker's lease.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn queue_admission(state: &str, retryable: bool, approval: bool) -> bool {
    use crate::task::adapted_task_transition;
    let state = state.trim();
    let token = state.to_ascii_lowercase();
    let state = token.as_str();
    (!approval || matches!(state, "created" | "queued"))
        && adapted_task_transition("execution", state, "queued", retryable) == Some(true)
}

/// Only an explicit decision on the original request can release this wait.
/// Actor and expiry checks remain fenced by the repository transaction.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn queue_approval(decision: &str) -> Option<(&'static str, &'static str)> {
    match decision {
        "approve" => Some(("queued", "approved")),
        "reject" => Some(("rejected", "approval_rejected")),
        _ => None,
    }
}

/// All releases clear lease_owner, lease_expires_at and heartbeat_at.
/// finished is absent to leave the timestamp alone, false to clear or true
/// to stamp it. The full code remains available for the history record.
#[derive(Debug)]
pub struct Release<'a> {
    pub state: &'a str,
    pub code: &'a str,
    pub finished: Option<bool>,
    pub reschedule: bool,
    pub clear_effects: bool,
    /// Some(true) starts a deadline, Some(false) retains the paused deadline.
    pub approval: Option<bool>,
}
impl<'a> Release<'a> {
    pub fn parked(state: &'a str, code: &'a str, parked: bool) -> Self {
        Self {
            state,
            code,
            finished: parked.then(|| TERMINAL.contains(&state)),
            reschedule: false,
            clear_effects: false,
            approval: None,
        }
    }
    pub fn change(
        (token, code, budget): (&'a str, &'a str, bool),
        open: bool,
        retry: bool,
        approval_held: bool,
    ) -> Self {
        let target = task_state("execution", token).unwrap_or(token);
        let (state, code) = queue_settle(target, code, budget, open);
        let reschedule = state == "queued" && retry;
        let terminal = TERMINAL.contains(&state);
        Self {
            state,
            code,
            finished: (terminal || reschedule).then_some(terminal),
            reschedule,
            clear_effects: code != VERIFY.1,
            approval: (state == "waiting_approval").then_some(!approval_held),
        }
    }
    pub fn last_error_code(&self) -> Option<&'a str> {
        // The DB limit is in characters, not UTF-8 bytes.
        let end = self
            .code
            .char_indices()
            .nth(64)
            .map_or(self.code.len(), |(i, _)| i);
        (!self.code.is_empty()).then_some(&self.code[..end])
    }
}

#[cfg(feature = "python")]
mod strict_json;
#[cfg(feature = "python")]
mod worker;
#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{queue_admission, queue_approval, Release};
    use crate::queue::queue_parent_status;
    use crate::{memory_graph::object, verification::Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyInt, PyList, PyString, PyTuple},
    };
    pub(super) type Value<'py> = Bound<'py, PyAny>;

    /// Parking and resuming cannot take over even an expired claim. Only
    /// recovery may do that, under the queue lock and its attempt fence.
    #[pyfunction]
    fn queue_claim_present(row: &Value<'_>) -> PyResult<bool> {
        let py = row.py();
        let state = row.getattr(intern!(py, "state"))?;
        Ok(
            super::task_state("execution", state.extract().unwrap_or("")) == Some("running")
                || row.getattr(intern!(py, "lease_owner"))?.is_truthy()?
                || row.getattr(intern!(py, "lease_expires_at"))?.is_truthy()?,
        )
    }

    /// Codex fences the job key and worker token. The same XCAGI job
    /// must also match its persisted user, tenant and owning task.
    #[pyfunction]
    fn queue_same_run<'py>(
        row: &Value<'py>,
        run_id: &Value<'py>,
        user_id: &Value<'py>,
        tenant_id: &Value<'py>,
        task_id: &Value<'py>,
    ) -> PyResult<bool> {
        let py = row.py();
        let id = row.getattr(intern!(py, "run_id"))?;
        let user = row.getattr(intern!(py, "user_id"))?;
        let tenant = row.getattr(intern!(py, "tenant_id"))?;
        let tenant = if tenant.is_truthy()? {
            tenant.str()?
        } else {
            intern!(py, "").clone()
        };
        let task = row.getattr(intern!(py, "task_id"))?;
        Ok(run_id.eq(id)? && user_id.eq(user)? && tenant_id.eq(tenant)? && task_id.eq(task)?)
    }

    /// A live claim defers startup (None), a parked state never dispatches
    /// (false). Check the retry budget only after proving the checkpoint safe.
    #[pyfunction(signature=(row, *, now=None, limit=None))]
    fn queue_recovery_admission(
        row: &Value<'_>,
        now: Option<&Value<'_>>,
        limit: Option<&Value<'_>>,
    ) -> PyResult<Option<bool>> {
        let py = row.py();
        let state = row.getattr(intern!(py, "state"))?;
        match super::task_state("execution", state.extract().unwrap_or("")) {
            Some("running") => {
                if let Some(at) = now {
                    let until = row.getattr(intern!(py, "lease_expires_at"))?;
                    if until.is_truthy()? && until.str()?.as_any().gt(at)? {
                        return Ok(None);
                    }
                }
            }
            Some("queued") => {}
            _ => return Ok(Some(false)),
        }
        if let Some(max) = limit {
            let count = row.getattr(intern!(py, "execution_count"))?;
            if count.is_truthy()? {
                return Ok(Some(py.get_type::<PyInt>().call1((count,))?.lt(max)?));
            }
            return Ok(Some(max.gt(0)?));
        }
        Ok(Some(true))
    }

    fn fields<'py>(
        release: &Release<'_>,
        now: &Value<'py>,
        retry: Option<(&Row<'py>, &Value<'py>)>,
    ) -> PyResult<Row<'py>> {
        let py = now.py();
        let fields = object!(py; state:release.state, lease_owner:py.None(), lease_expires_at:py.None(),
            heartbeat_at:py.None(), last_error_code:release.last_error_code(), updated_at:now);
        if let Some((body, clock)) = retry.filter(|_| release.reschedule) {
            let at = clock.call0()?;
            fields.set_item(intern!(py, "available_at"), &at)?;
            body.set_item(intern!(py, "available_at"), at)?;
        }
        if let Some(finished) = release.finished {
            fields.set_item(intern!(py, "finished_at"), finished.then_some(now))?;
        }
        Ok(fields)
    }

    #[pyfunction(signature=(state,code,now,parked=true))]
    fn queue_release<'py>(
        state: &str,
        code: &str,
        now: &Value<'py>,
        parked: bool,
    ) -> PyResult<Row<'py>> {
        fields(&Release::parked(state, code, parked), now, None)
    }

    /// Codex state/runtime/memories.rs refreshes ownership and lease together.
    /// Keep live SQL expressions for both counters, never a stale scan value.
    #[pyfunction]
    fn queue_takeover<'py>(
        row: &Value<'py>,
        recovered: bool,
        unverified: bool,
        exhausted: bool,
        current: &Value<'py>,
        lease: &Value<'py>,
    ) -> PyResult<(Row<'py>, &'static str)> {
        let (state, code) = crate::queue::queue_claim(recovered, unverified, exhausted);
        if state != "running" {
            return Ok((queue_release(state, code, current, true)?, code));
        }
        let py = row.py();
        let (owner, values): (Value<'_>, Row<'_>) = lease.call0()?.extract()?;
        values.set_item(intern!(py, "state"), state)?;
        values.set_item(intern!(py, "lease_owner"), owner)?;
        for (key, increment) in [
            (intern!(py, "execution_count"), 1),
            (intern!(py, "recovery_count"), i32::from(recovered)),
        ] {
            values.set_item(key, row.getattr(key)?.add(increment)?)?;
        }
        Ok((values, code))
    }

    #[pyfunction]
    fn queue_enqueue<'py>(now: &Value<'py>) -> PyResult<Row<'py>> {
        let values = queue_release("queued", "", now, true)?;
        values.set_item("available_at", now)?;
        Ok(values)
    }

    /// Append the original lifecycle entry, without acquiring or publishing a
    /// SQL receipt. The host writes this staged body only if its state CAS wins.
    #[pyfunction(signature=(body, *, at, source, target, code, actor))]
    fn queue_remember<'py>(
        body: &Value<'py>,
        at: &Value<'py>,
        source: &Value<'py>,
        target: &Value<'py>,
        code: &Value<'py>,
        actor: &Value<'py>,
    ) -> PyResult<()> {
        let py = body.py();
        let key = intern!(py, "history");
        let history = if let Ok(row) = body.cast_exact::<PyDict>() {
            if let Some(items) = row.get_item(key)? {
                items
            } else {
                let items = PyList::empty(py).into_any();
                row.set_item(key, &items)?;
                items
            }
        } else {
            body.call_method1("setdefault", (key, PyList::empty(py)))?
        };
        let entry = object!(py; at: at, from: source, to: target, code: code, actor: actor);
        if let Ok(items) = history.cast_exact::<PyList>() {
            items.append(entry)?;
        } else {
            history.call_method1("append", (entry,))?;
        }
        Ok(())
    }

    #[pyfunction(signature=(body, request, now, approval, retry_at, source=None, stage_history=false))]
    fn queue_change<'py>(
        body: &Row<'py>,
        request: (&str, &str, bool),
        now: &Value<'py>,
        approval: (Value<'py>, bool),
        retry_at: &Value<'py>,
        source: Option<Value<'py>>,
        stage_history: bool,
    ) -> PyResult<(Row<'py>, Bound<'py, pyo3::types::PyString>)> {
        let py = now.py();
        let stamp = intern!(py, "approval_requested_at");
        let (approver, preserve) = approval;
        let update = Release::change(
            request,
            dict_field!(body, "effects").is_truthy()?,
            !retry_at.is_none(),
            preserve && body.contains(stamp)?,
        );
        let values = fields(&update, now, Some((body, retry_at)))?;
        if update.clear_effects {
            body.set_item(intern!(py, "effects"), PyList::empty(py))?;
        }
        if let Some(refresh) = update.approval {
            body.set_item(intern!(py, "approver"), approver)?;
            if refresh {
                body.set_item(stamp, now)?;
            }
        }
        // Finish the original state patch and history in one native staging
        // call. The SQL transaction, lease and updated_at checks are unchanged.
        let code = pyo3::types::PyString::new(py, update.code);
        if stage_history {
            let source = source.unwrap_or_else(|| py.None().into_bound(py));
            queue_remember(
                body.as_any(),
                now,
                &source,
                &dict_field!(&values, "state"),
                code.as_any(),
                intern!(py, "").as_any(),
            )?;
        }
        Ok((values, code))
    }
    // None means unreadable, not delegated. A parked Xiaox parent never
    // consumes the approval deadline belonging to its child.
    #[pyfunction]
    fn queue_owns_approval(metadata: &Value<'_>) -> PyResult<Option<bool>> {
        use crate::context::View;
        if !metadata.is_object() {
            return Ok(None);
        }
        for key in ["task_context", "runtime_context"] {
            let value = metadata.field(key)?;
            if !value.is_null() && !value.is_object() {
                return Ok(None);
            }
        }
        let decision = metadata.field("approval_decision")?;
        if !decision.is_null() && !decision.field("decision")?.is_string() {
            return Ok(None);
        }
        Ok(Some(!metadata.field("runtime_type")?.equals("xiaox")?))
    }

    // Keep the host ISO codec for naive legacy UTC and offset timestamps.
    // Only a missing time can inherit the original row time. A sweep may skip
    // unreadable evidence, but a direct approval must fail closed.
    #[pyfunction]
    fn queue_approval_window<'py>(
        body: &Row<'py>,
        updated: &Value<'py>,
        current: &Value<'py>,
        timeout: f64,
        scan: bool,
        parse: &Value<'py>,
        error: &Value<'py>,
    ) -> PyResult<Option<(Value<'py>, bool)>> {
        let py = body.py();
        let empty = intern!(py, "").clone().into_any();
        let raw = dict_field!(body, "approval_requested_at");
        let at = if raw.is_none() || raw.eq(&empty)? {
            if updated.is_truthy()? {
                updated.clone()
            } else {
                empty
            }
        } else if raw.is_instance_of::<PyString>() {
            raw
        } else {
            empty
        };
        let observed = parse.call1((current,))?;
        let started = match parse.call1((&at,)) {
            Err(cause) if cause.is_instance_of::<pyo3::exceptions::PyValueError>(py) => {
                if scan {
                    return Ok(None);
                }
                let err = PyErr::from_value(error.call1(("审批申请时间无效，需核对原始记录",))?);
                err.set_cause(py, Some(cause));
                return Err(err);
            }
            result => result?,
        };
        let due = observed
            .sub(started)?
            .call_method0(intern!(py, "total_seconds"))?
            .extract::<f64>()?
            >= timeout;
        Ok((due || !scan).then_some((at, due)))
    }

    /// As with Codex stage-1 claims, classify the original record before writing.
    /// A stored run which failed decoding is never a standalone queue.
    #[pyfunction]
    fn queue_approval_expiry<'py>(
        run: &Value<'py>,
        row: &Value<'py>,
        standalone: bool,
        due: bool,
        same: &Value<'py>,
        approval: &Value<'py>,
    ) -> PyResult<Option<&'static str>> {
        if run.is_none() {
            return Ok(standalone.then_some(if due { "queue" } else { "pending" }));
        }
        let Some(owns) = queue_owns_approval(&run.getattr("metadata")?)? else {
            return Ok(None);
        };
        if !same.call1((run, row))?.is_truthy()? {
            return Ok(None);
        }
        Ok(Some(if !due {
            "pending"
        } else if !owns {
            "delegated"
        } else if run.getattr("status")?.eq("waiting_user")?
            && approval.call1((run,))?.eq("pending")?
        {
            "run"
        } else {
            "queue"
        }))
    }

    #[pyfunction]
    pub(super) fn queue_initial(current: &Row<'_>, pending: &Row<'_>) -> PyResult<bool> {
        Ok(dict_field!(current, "generation").eq(0)?
            && dict_field!(pending, "generation").eq(0)?
            && dict_field!(current, "runtime_status").eq("not_started")?
            && !dict_field!(current, "calls").is_truthy()?)
    }

    #[pyfunction(signature=(current, waiting_model=false))]
    pub(super) fn queue_effects_open(current: &Row<'_>, waiting_model: bool) -> PyResult<bool> {
        if crate::request::model_unsettled(current, false)? && !waiting_model {
            return Ok(true);
        }
        if let Some(calls) = current.get_item("calls")? {
            for (_, call) in calls.cast::<PyDict>()?.iter() {
                let state = dict_field!(call.cast::<PyDict>()?, "state");
                state.hash()?;
                if matches!(state.extract::<&str>(), Ok("claimed" | "unknown")) {
                    return Ok(true);
                }
            }
        }
        Ok(false)
    }

    #[pyfunction]
    fn queue_verdict<'py>(
        result: &Value<'py>,
        current: &Row<'py>,
        pending: &Row<'py>,
        waiting_model: bool,
        verified: &Value<'py>,
        original: &Value<'py>,
    ) -> PyResult<&'static str> {
        crate::queue::queue_verdict(
            result,
            current.as_any(),
            || verified.call0()?.is_truthy(),
            || queue_effects_open(current, waiting_model),
            || Ok(queue_initial(current, pending)? && original.call0()?.is_truthy()?),
        )
    }

    // This single layout serves ORM rows returned by fenced writes and
    // projected rows returned by the existing read-only SQL session. No
    // secondary database or queue is introduced; callers own all SQL fences.
    const RECORD_FIELDS: [&str; 17] = [
        "run_id",
        "task_id",
        "user_id",
        "tenant_id",
        "state",
        "priority",
        "available_at",
        "lease_owner",
        "lease_expires_at",
        "heartbeat_at",
        "execution_count",
        "recovery_count",
        "requested_by",
        "last_error_code",
        "created_at",
        "updated_at",
        "finished_at",
    ];

    fn record_args<'py>(
        row: &Value<'py>,
        canonical: &Value<'py>,
        projected: bool,
    ) -> PyResult<Vec<Value<'py>>> {
        let py = row.py();
        let mut args = Vec::with_capacity(RECORD_FIELDS.len());
        static NAMES: pyo3::sync::PyOnceLock<Vec<Py<PyString>>> = pyo3::sync::PyOnceLock::new();
        let names = NAMES.get_or_init(py, || {
            RECORD_FIELDS
                .iter()
                .map(|name| PyString::intern(py, name).unbind())
                .collect()
        });
        for (i, field) in names.iter().enumerate() {
            let raw = if projected {
                row.get_item(i)?
            } else {
                row.getattr(field.bind(py))?
            };
            let text = |value: Value<'py>| -> PyResult<Value<'py>> {
                if value.is_exact_instance_of::<PyString>() {
                    Ok(value)
                } else {
                    Ok(value.str()?.into_any())
                }
            };
            let number = |value: Value<'py>| -> PyResult<Value<'py>> {
                if value.is_exact_instance_of::<PyInt>() {
                    Ok(value)
                } else {
                    py.get_type::<PyInt>().call1((value,))
                }
            };
            let value = match i {
                0..=2 => text(raw)?,
                4 => canonical.call1((text(raw)?,))?,
                5 => {
                    if raw.is_none() {
                        100i32.into_pyobject(py)?.into_any()
                    } else {
                        number(raw)?
                    }
                }
                10 | 11 => {
                    if raw.is_truthy()? {
                        number(raw)?
                    } else {
                        0i32.into_pyobject(py)?.into_any()
                    }
                }
                _ => {
                    if raw.is_truthy()? {
                        text(raw)?
                    } else {
                        intern!(py, "").clone().into_any()
                    }
                }
            };
            args.push(value);
        }
        Ok(args)
    }

    #[pyfunction]
    fn queue_record_model<'py>(
        row: &Value<'py>,
        canonical: &Value<'py>,
        model: &Value<'py>,
    ) -> PyResult<Value<'py>> {
        model.call1(PyTuple::new(row.py(), record_args(row, canonical, false)?)?)
    }

    #[pyfunction]
    fn queue_record_models<'py>(
        rows: &Value<'py>,
        canonical: &Value<'py>,
        model: &Value<'py>,
    ) -> PyResult<Row<'py>> {
        let py = rows.py();
        let result = PyDict::new(py);
        for row in rows.try_iter()? {
            let row = row?;
            let args = record_args(&row, canonical, true)?;
            let id = args[0].clone();
            result.set_item(id, model.call1(PyTuple::new(py, args)?)?)?;
        }
        Ok(result)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("QUEUE_RECORD_FIELDS", PyTuple::new(m.py(), RECORD_FIELDS)?)?;
        native_functions!(m;
            queue_record_model, queue_record_models, queue_parent_status, queue_owns_approval,
            queue_initial, queue_effects_open, queue_verdict, queue_release, queue_enqueue,
            queue_admission, queue_approval, queue_recovery_admission, queue_remember,
            queue_change, queue_takeover, queue_approval_expiry, queue_same_run, queue_approval_window, queue_claim_present,
        )?;
        super::worker::register(m)?;
        super::strict_json::register(m)
    }
}

#[test]
fn release_waits_for_unresolved_effects() {
    assert_eq!(queue_approval("approve"), Some(("queued", "approved")));
    assert_eq!(
        queue_approval("reject"),
        Some(("rejected", "approval_rejected"))
    );
    assert_eq!(queue_approval("Approve"), None);
    let attempt = ("failed", "timeout", true);
    let hold = Release::change(attempt, true, true, false);
    assert_eq!((hold.state, hold.code), VERIFY);
    assert!(!hold.reschedule && !hold.clear_effects && hold.finished.is_none());
    let retry = Release::change(attempt, false, true, false);
    assert!(retry.reschedule && retry.clear_effects);
    assert_eq!(retry.finished, Some(false));
    let code = "验".repeat(70);
    let done = Release::change(("completed", &code, false), false, true, false);
    assert_eq!(done.finished, Some(true));
    assert_eq!(done.last_error_code().unwrap().chars().count(), 64);
}
