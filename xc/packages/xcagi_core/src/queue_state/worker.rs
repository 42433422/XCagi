//! Codex agent/control/resume.rs reuses a live thread before recovering a
//! missing one. Here an admitted SQL turn without a receipt must never replay.
use super::python::{queue_effects_open, queue_initial, Value};
use crate::{
    context::View,
    lifecycle::{bound_queue_turn, interrupted_queue_receipt, runtime_request_key},
    memory_graph::object,
    queue::{queue_parent_status, queue_verdict},
    verification::Row,
};
use pyo3::{intern, prelude::*, types::PyDict};

fn reject<T>(error: &Value<'_>, code: &str, reason: &str) -> PyResult<T> {
    Err(PyErr::from_value(error.call1((code, reason))?))
}

type Start<'py> = (Row<'py>, Option<String>, Option<Value<'py>>);

#[pyfunction]
fn queue_worker_start<'py>(
    run: &Value<'py>,
    error: &Value<'py>,
    failure: &Value<'py>,
) -> PyResult<Start<'py>> {
    let py = run.py();
    let meta = run.getattr("metadata")?;
    let Ok(pending) = meta.field("_xiaox_queued_request")?.cast_into::<PyDict>() else {
        return reject(error, "request_missing", "原任务缺少已保存的队列请求");
    };
    let key = pending.as_any().get_item("request_key")?;
    let requests = meta.field("runtime_requests")?;
    if dict_field!(&pending, "state").eq("returned")? && requests.is_object() {
        if let Some(original) = requests.cast::<PyDict>()?.get_item(&key)? {
            let result = original.field("result")?;
            if result.is_object() {
                return Ok((pending, None, Some(result)));
            }
        }
    }
    let Some(turn) = bound_queue_turn(run, &key)? else {
        return reject(error, "binding_conflict", "后台轮次与原始请求不一致");
    };
    let worker = runtime_request_key(&turn, run.getattr("user_id")?.extract()?);
    let previous = requests.cast::<PyDict>()?.get_item(worker)?;
    let Some(row) = previous.filter(|row| !row.is_none()) else {
        return Ok((pending, Some(turn), None));
    };
    let saved = row.field("result")?;
    let result = if saved.is_object() {
        saved
    } else if let Some(receipt) = interrupted_queue_receipt(run, &key)? {
        receipt
    } else {
        let unknown = failure.call(
            ("reconciliation_required", "后台请求结果尚未确定，未重放"),
            Some(&object!(py; run_id: run.getattr("run_id")?)),
        )?;
        unknown.set_item("execution_state", "unknown")?;
        unknown.set_item("reconciliation_required", true)?;
        unknown
    };
    Ok((pending, Some(turn), Some(result)))
}

#[pyfunction(signature=(run, pending, turn, error, recheck=false))]
fn queue_worker_claim(
    run: &Value<'_>,
    pending: &Row<'_>,
    turn: &str,
    error: &Value<'_>,
    recheck: bool,
) -> PyResult<()> {
    let meta = run.getattr("metadata")?;
    let changed = || reject(error, "binding_conflict", "接单时原请求已变化");
    if recheck {
        let worker = runtime_request_key(turn, run.getattr("user_id")?.extract()?);
        if bound_queue_turn(run, &dict_field!(pending, "request_key"))?.as_deref() != Some(turn)
            || meta.field("runtime_requests")?.contains(worker)?
        {
            return changed();
        }
    }
    let current = meta.field("xiaox_runtime")?;
    let generation = current.call_method1("get", ("generation", 0))?;
    if generation.eq(pending.as_any().get_item("generation")?)?
        && !crate::request::model_unsettled(current.cast()?, false)?
    {
        Ok(())
    } else if recheck {
        changed()
    } else {
        reject(
            error,
            "reconciliation_required",
            "原运行状态已变化，不能重放队列请求",
        )
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn queue_worker_finish<'py>(
    run: &Value<'py>,
    pending: &Row<'py>,
    turn: &str,
    result: &Row<'py>,
    error: &Value<'py>,
    checkpoint: &Value<'py>,
    verified: &Value<'py>,
    withhold: &Value<'py>,
) -> PyResult<Option<String>> {
    let key = dict_field!(pending, "request_key");
    if bound_queue_turn(run, &key)?.as_deref() != Some(turn) {
        return reject(error, "binding_conflict", "队列请求已变化");
    }
    let py = run.py();
    let meta = run.getattr("metadata")?;
    let current = meta.field("xiaox_runtime")?;
    let runtime = current.cast::<PyDict>()?;
    let token = dict_field!(result, "pending_model_checkpoint");
    let waiting = token.is_truthy()? && token.eq(checkpoint.call0()?)?;
    // bound_queue_turn already checked the outer request's key and queued state.
    match queue_verdict(
        result.as_any(),
        &current,
        || verified.call0()?.is_truthy(),
        || queue_effects_open(runtime, waiting),
        || {
            Ok(queue_initial(runtime, pending)?
                && !run.getattr("tool_calls")?.is_truthy()?
                && !run.getattr("steps")?.is_truthy()?
                && meta.field("runtime_requests")?.len()? == 1)
        },
    )? {
        "partial" => {
            result.set_item("retryable", false)?;
            result.set_item("reconciliation_required", true)?;
        }
        "unknown" => {
            if dict_field!(result, "ok").is_true() {
                withhold.call(
                    (result,),
                    Some(&object!(py; status:"unknown",
                    error:"执行或模型计量结果尚未确定，请核对原任务回执")),
                )?;
            }
            result.update(
                object!(py; ok:false, business_completed:false, verified_operations:false,
                execution_state:"unknown", exit_status:"unknown", reconciliation_required:true)
                .as_mapping(),
            )?;
        }
        "not_started" => result.set_item("execution_started", false)?,
        _ => {}
    }
    let reconcile = dict_field!(result, "reconciliation_required").is_truthy()?;
    if reconcile {
        meta.set_item("non_retryable", true)?;
        meta.set_item(
            "recovery",
            object!(py; state:"manual_reconciliation_required"),
        )?;
        runtime.update(
            object!(py; revoked:true, coordinator_active:false,
            close_reason:"reconciliation_required")
            .as_mapping(),
        )?;
    }
    let state = dict_field!(result, "execution_state");
    let status = run.getattr("status")?;
    let token = if state.is_truthy()? {
        state.extract()?
    } else {
        ""
    };
    Ok(queue_parent_status(status.extract()?, token, reconcile).map(str::to_owned))
}

native_functions!(pub(super) register; queue_worker_start, queue_worker_claim, queue_worker_finish);
