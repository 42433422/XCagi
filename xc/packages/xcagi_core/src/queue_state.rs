//! As with Codex AgentExecutionGuard, releasing a worker is separate from
//! completing its task. The host publishes the resulting patch under CAS.
use crate::{
    queue::{queue_settle, VERIFY},
    task::{task_state, TERMINAL},
};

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
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::Release;
    use crate::{memory_graph::object, verification::Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList},
    };
    type Value<'py> = Bound<'py, PyAny>;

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

    #[pyfunction]
    fn queue_change<'py>(
        body: &Row<'py>,
        request: (&str, &str, bool),
        now: &Value<'py>,
        approval: (Value<'py>, bool),
        retry_at: &Value<'py>,
    ) -> PyResult<(Row<'py>, String)> {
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
        Ok((values, update.code.to_owned()))
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(queue_release, m)?)?;
        m.add_function(wrap_pyfunction!(queue_change, m)?)
    }
}

#[test]
fn release_waits_for_unresolved_effects() {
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
