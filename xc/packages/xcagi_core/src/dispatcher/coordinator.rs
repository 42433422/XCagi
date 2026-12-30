//! Adapt Codex AgentTreeMembership and SpawnReservation to a durable worker
//! lease. A queue claim may outlive startup, but a failed spawn never owns
//! capacity. Only the coordinator may restart after all generations drain.

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Admission {
    Wait,
    Wake,
    Renew,
    Claim,
}

pub fn admission<E>(
    stop: bool,
    occupied: usize,
    limit: usize,
    launched: usize,
    due: impl FnOnce() -> Result<bool, E>,
) -> Result<Admission, E> {
    Ok(if stop || occupied >= limit {
        Admission::Wait
    } else if launched >= limit {
        Admission::Wake
    } else if due()? {
        Admission::Renew
    } else {
        Admission::Claim
    })
}

// A renewal does not consume a launch. A synchronous completion still does.
// Stop signals are generation-specific and checked on both sides of claim I/O.
pub fn fill<E>(
    mut next: impl FnMut(usize) -> Result<Admission, E>,
    mut renew: impl FnMut() -> Result<(), E>,
    mut launch: impl FnMut() -> Result<bool, E>,
) -> Result<bool, E> {
    for admitted in 0.. {
        match next(admitted)? {
            Admission::Wait => return Ok(false),
            Admission::Wake => return Ok(true),
            Admission::Renew => renew()?,
            Admission::Claim => {}
        }
        if !launch()? {
            break;
        }
    }
    Ok(false)
}

#[test]
fn immediate_completion_yields_and_does_not_starve_renewal() {
    use std::cell::RefCell;
    let events = RefCell::new(Vec::new());
    let wake = fill(
        |n| admission(false, 0, 2, n, || Ok::<_, ()>(n == 1)),
        || {
            events.borrow_mut().push("renew");
            Ok(())
        },
        || {
            events.borrow_mut().push("start");
            Ok(true)
        },
    );
    assert_eq!(wake, Ok(true));
    assert_eq!(*events.borrow(), ["start", "renew", "start"]);
    for (stop, occupied) in [(true, 0), (false, 2)] {
        assert_eq!(
            fill::<()>(
                |n| admission(stop, occupied, 2, n, || panic!()),
                || panic!(),
                || panic!()
            ),
            Ok(false)
        );
    }
}

#[cfg(feature = "python")]
pub(super) mod host {
    use super::super::{workers::WorkerSlots, Value};
    use pyo3::{
        exceptions::{PyOSError, PyRuntimeError},
        intern,
        prelude::*,
        types::IntoPyDict,
    };

    // Never retain a PyO3 borrow across thread startup, SQL, event waits or
    // user code. A worker may release its own slot before start() returns.
    pub(in crate::dispatcher) fn locked<T>(
        lock: &Value<'_>,
        work: impl FnOnce() -> PyResult<T>,
    ) -> PyResult<T> {
        let py = lock.py();
        lock.call_method0(intern!(py, "acquire"))?;
        let result = work();
        lock.call_method0(intern!(py, "release"))?;
        result
    }
    fn stopped(event: &Value<'_>) -> PyResult<bool> {
        event
            .call_method0(intern!(event.py(), "is_set"))?
            .is_truthy()
    }
    fn report<'py>(logger: &Value<'py>, message: &str, error: PyErr) -> PyResult<()> {
        let kwargs = [("exc_info", error.value(logger.py()))].into_py_dict(logger.py())?;
        logger.call_method("exception", (message,), Some(&kwargs))?;
        Ok(())
    }
    #[pyfunction]
    pub(crate) fn run_coordinator(
        dispatcher: &Value<'_>,
        clock: &Value<'_>,
        event: &Value<'_>,
        errors: &Value<'_>,
        logger: &Value<'_>,
    ) -> PyResult<()> {
        let py = dispatcher.py();
        let lock = dispatcher.getattr(intern!(py, "_active_lock"))?;
        let slots = dispatcher
            .getattr(intern!(py, "_active"))?
            .cast_into::<WorkerSlots>()?;
        let wake = dispatcher.getattr(intern!(py, "_wake"))?;
        let stopping = || stopped(&dispatcher.getattr(intern!(py, "_stop"))?);
        loop {
            let exit = locked(&lock, || {
                let stopped = stopping()?;
                let restart = slots.try_borrow_mut()?.after_drain(stopped);
                match restart {
                    Some(false) => dispatcher.setattr("_coordinator", py.None())?,
                    Some(true) => dispatcher.setattr("_stop", event.call0()?)?,
                    None => {}
                }
                Ok(restart == Some(false))
            })?;
            if exit {
                return Ok(());
            }
            let method = if stopping()? {
                intern!(py, "_prune_and_heartbeat")
            } else {
                intern!(py, "_dispatch_available")
            };
            let failed = match dispatcher.call_method0(method) {
                Ok(_) => false,
                Err(e) if e.is_instance(py, errors) => {
                    report(logger, "agent task dispatcher cycle failed; retrying", e)?;
                    true
                }
                Err(e) => return Err(e),
            };
            let delay = locked(&lock, || {
                let stopped = stopping()?;
                let poll = dispatcher
                    .getattr(intern!(py, "_poll_seconds"))?
                    .extract()?;
                let now = clock.call0()?.extract()?;
                slots
                    .try_borrow()?
                    .wait_delay(py, stopped, poll, failed, now)
            })?;
            if let Some(delay) = delay {
                wake.call_method1(intern!(py, "wait"), (delay,))?;
                wake.call_method0(intern!(py, "clear"))?;
            }
        }
    }
    #[pyfunction]
    pub(crate) fn dispatch_workers(
        dispatcher: &Value<'_>,
        clock: &Value<'_>,
        check: &Value<'_>,
        logger: &Value<'_>,
    ) -> PyResult<()> {
        let py = dispatcher.py();
        let generation = dispatcher.getattr(intern!(py, "_stop"))?;
        let slots = dispatcher
            .getattr(intern!(py, "_active"))?
            .cast_into::<WorkerSlots>()?;
        let limit = dispatcher.getattr(intern!(py, "_max_workers"))?.extract()?;
        let lock = dispatcher.getattr(intern!(py, "_active_lock"))?;
        let verify = || {
            check.call1((
                dispatcher.getattr(intern!(py, "_run_repo"))?,
                dispatcher.getattr(intern!(py, "_execution_repo"))?,
            ))
        };
        let renew = || {
            dispatcher
                .call_method0(intern!(py, "_prune_and_heartbeat"))
                .map(drop)
        };
        verify()?;
        renew()?;
        dispatcher.call_method0(intern!(py, "_recover_outcomes"))?;
        dispatcher.call_method0(intern!(py, "_diagnose_runs"))?;
        let wake = super::fill(
            |n| {
                locked(&lock, || {
                    let stop = stopped(&generation)?;
                    let now = clock.call0()?.extract()?;
                    slots.try_borrow()?.decide(py, stop, limit, n, now)
                })
            },
            renew,
            || {
                verify()?;
                if stopped(&generation)? {
                    return Ok(false);
                }
                let item = dispatcher.call_method0(intern!(py, "_claim_worker"))?;
                if item.is_none() {
                    return Ok(false);
                }
                locked(&lock, || {
                    if stopped(&generation)? {
                        return Ok(false);
                    }
                    let row = item.getattr(intern!(py, "execution"))?;
                    let id = row.getattr(intern!(py, "run_id"))?;
                    let owner = item.getattr(intern!(py, "owner_id"))?;
                    let count = row.getattr(intern!(py, "execution_count"))?.extract()?;
                    let claim = || -> PyResult<_> {
                        Ok((id.extract::<String>()?, owner.extract::<String>()?, count))
                    };
                    let thread = item.getattr(intern!(py, "thread"))?;
                    let due = clock.call0()?.extract::<f64>()?
                        + dispatcher
                            .getattr(intern!(py, "_heartbeat_seconds"))?
                            .extract::<f64>()?;
                    item.setattr(intern!(py, "next_heartbeat_at"), due)?;
                    if !slots
                        .try_borrow_mut()?
                        .register(py, claim()?, item.unbind(), limit)?
                    {
                        return Ok(false);
                    }
                    if let Err(e) = thread.call_method0(intern!(py, "start")) {
                        if !e.is_instance_of::<PyRuntimeError>(py)
                            && !e.is_instance_of::<PyOSError>(py)
                        {
                            return Err(e);
                        }
                        slots.try_borrow_mut()?.release(claim()?);
                        report(
                            logger,
                            &format!("agent task worker could not start for {id}"),
                            e,
                        )?;
                        return Ok(false);
                    }
                    Ok(true)
                })
            },
        )?;
        if wake {
            dispatcher
                .getattr(intern!(py, "_wake"))?
                .call_method0("set")?;
        }
        Ok(())
    }
}
