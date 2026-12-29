//! The chat request survives its worker. Match the original run before
//! accepting an interrupted worker, as in Codex agent/control/interrupt.rs.
use sha2::{Digest, Sha256};

fn digest(value: &impl serde::Serialize) -> String {
    let mut hash = Sha256::new();
    serde_json::to_writer(&mut hash, value).expect("infallible string identity");
    format!("{:x}", hash.finalize())
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn queue_worker_turn(run_id: &str, key: &str) -> String {
    format!("queue_{}", digest(&[run_id, key]))
}

/// Field order is the sorted, compact UTF-8 representation in the SQL ledger.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn runtime_request_key(turn_id: &str, owner: &str) -> String {
    #[derive(serde::Serialize)]
    struct Request<'a> {
        owner: &'a str,
        turn_id: &'a str,
    }
    digest(&Request { owner, turn_id })
}

#[test]
fn preserves_original_utf8_ledger_keys() {
    let key = runtime_request_key("收据\"\\\n", "订单员");
    assert_eq!(
        key,
        "14a5dc5a912e3c9aa4276c5b54c08d185122cea5fadf14affe90c459c388a4fa"
    );
    assert_eq!(
        queue_worker_turn("小 X/🧵", &key),
        "queue_da81afd466c183a68ca5586253d8c67914294a4b25b59ff0db40999a77f7fbd9"
    );
}

#[cfg(feature = "python")]
pub(super) mod host {
    use super::*;
    use crate::context::{Meter, View};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBool, PyDict},
    };
    type Obj<'py> = Bound<'py, PyAny>;

    /// Shared by admission, claim, recovery and publication, including
    /// continuation jobs whose outer key need not be a user turn digest.
    #[pyfunction]
    fn bound_queue_turn(run: &Obj<'_>, key: &Obj<'_>) -> PyResult<Option<String>> {
        let Some(id) = key.string() else {
            return Ok(None);
        };
        let meta = run.getattr(intern!(run.py(), "metadata"))?;
        let pending = meta.field("_xiaox_queued_request")?;
        if !pending.field("request_key")?.same(key)? || !pending.field("state")?.equals("queued")? {
            return Ok(None);
        }
        let Ok(requests) = meta.field("runtime_requests")?.cast_into::<PyDict>() else {
            return Ok(None);
        };
        let Some(row) = requests.get_item(key)? else {
            return Ok(None);
        };
        let turn = queue_worker_turn(run.getattr("run_id")?.extract()?, id);
        Ok((row.field("state")?.equals("queued")?
            && pending.field("worker_turn_id")?.string() == Some(&turn))
        .then_some(turn))
    }

    #[pyfunction]
    fn interrupted_queue_receipt<'py>(
        run: &Obj<'py>,
        key: &Obj<'py>,
    ) -> PyResult<Option<Obj<'py>>> {
        let Some(turn) = bound_queue_turn(run, key)? else {
            return Ok(None);
        };
        let meta = run.getattr("metadata")?;
        let binding = meta.field("xiaox_runtime")?;
        let generation = meta.field("_xiaox_queued_request")?.field("generation")?;
        let closed = binding.field("generation")?;
        let no = PyBool::new(run.py(), false);
        if !run.getattr("status")?.equals("blocked")?
            || !generation.integer()
            || !closed.integer()
            || !closed.eq(generation.add(1)?)?
            || !binding.field("coordinator_active")?.is(no)
            || !binding.field("revoked")?.is_true()
        {
            return Ok(None);
        }
        let worker_key = runtime_request_key(&turn, run.getattr("user_id")?.extract()?);
        let Some(worker) = meta
            .field("runtime_requests")?
            .cast::<PyDict>()?
            .get_item(worker_key)?
        else {
            return Ok(None);
        };
        let result = run.getattr("final_output")?.field("xiaox_result")?;
        Ok((worker.field("state")?.equals("interrupted")?
            && worker.field("turn_id")?.string() == Some(&turn)
            && result.field("run_id")?.same(&run.getattr("run_id")?)?
            && result.field("execution_state")?.equals("unknown")?
            && result.field("reconciliation_required")?.is_true()
            && result.field("ok")?.is(no))
        .then_some(result))
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(queue_worker_turn, m)?)?;
        m.add_function(wrap_pyfunction!(runtime_request_key, m)?)?;
        m.add_function(wrap_pyfunction!(bound_queue_turn, m)?)?;
        m.add_function(wrap_pyfunction!(interrupted_queue_receipt, m)?)
    }
}
