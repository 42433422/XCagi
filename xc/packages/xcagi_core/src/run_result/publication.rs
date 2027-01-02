//! Codex records terminal turn errors separately from the event stream.
//! XCAGI must also fence an unconfirmed write even after a completed turn.
use super::{runtime_goal_status, runtime_receipt_status, Value, WAITING};
use crate::verification::{flag, text, Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PyString},
};

// Write directly into the caller's envelope. Status and the corresponding
// publication flags must be selected together, including early failures.
macro_rules! publish {
    ($result:ident, $($key:ident : $value:expr),+ $(,)?) => {
        $($result.set_item(intern!($result.py(), stringify!($key)), $value)?;)+
    };
}

fn default_text<'py>(row: &Row<'py>, key: &str, default: &str) -> PyResult<Bound<'py, PyString>> {
    if let Some(v) = row.get_item(key)? {
        if v.is_truthy()? {
            return v.str();
        }
    }
    Ok(PyString::new(row.py(), default))
}

fn waiting(result: &Row<'_>, rows: &Bound<'_, PyList>, calls: &Bound<'_, PyList>) -> PyResult<()> {
    let mut pending = false;
    let mut clarification = None;
    for (row, call) in rows.iter().zip(calls.iter()) {
        let state = call.get_item("execution_state")?;
        if !WAITING.contains(&state.extract::<&str>()?) {
            continue;
        }
        let receipt = crate::runtime_receipts::mapping(row.cast()?, "receipt")?;
        let input = dict_field!(&receipt, "needs_user_input");
        if !pending {
            pending = match receipt.get_item("pending_approval")? {
                Some(v) => v.is_truthy()?,
                None => !input.is_truthy()?,
            };
        }
        if clarification.is_none() && flag(&receipt, "needs_user_input", true)? {
            clarification = crate::verification::child(&receipt, "clarification")?;
        }
    }
    publish!(result, exit_status: "waiting_user", execution_state: "waiting_user",
        pending_approval: pending, output: "业务任务正在等待审批或授权，尚未完成。");
    if let Some(prompt) = clarification {
        let copy = result.py().import("copy")?.getattr("deepcopy")?;
        let question = default_text(&prompt, "question", "请补充原任务信息")?;
        publish!(result, needs_user_input: true, clarification: copy.call1((prompt, ))?,
            clarification_question: &question, output: question);
    }
    Ok(())
}

#[pyfunction]
fn project_runtime_receipts<'py>(
    result: &Row<'py>,
    rows: &Bound<'py, PyList>,
    metadata: &Row<'py>,
    runtime: &str,
    evidence: (Value<'py>, Value<'py>, Value<'py>, Value<'py>),
    display: (Value<'py>, Value<'py>, Value<'py>),
) -> PyResult<Option<&'static str>> {
    let (snapshot, unsettled, verify, steps) = &evidence;
    let (read_error, read_message, unknown_message) = &display;
    publish!(result, ok: false, business_completed: false, verified_operations: false, reply_completed: false);
    let sql = text(result, "error_code", "raw_sql_refused")?;
    if sql || text(result, "error_code", "tool_evidence_missing")? {
        let status = if sql { "blocked" } else { "failed" };
        publish!(result, runtime_status: runtime, runtime_completed: runtime=="completed",
            exit_status: status, execution_state: status);
        if sql {
            publish!(result, error: "当前不开放原始 SQL 执行，已拒绝。", output: default_text(result, "output", "当前不开放原始 SQL 执行或删除数据表。")?, goal_response: "");
        } else {
            publish!(result, error: default_text(result, "error", "任务要求查询或操作平台业务数据，但未调用任何平台工具，未取得执行回执，结果未发布。")?,
                output: "未能调用平台工具核实业务数据，本轮不提供推测结果。请重试。", goal_response: "");
            let messages = PyList::empty(result.py());
            if let Some(history) = result.get_item("session_messages")? {
                for item in history.try_iter()? {
                    let item = item?;
                    if text(item.cast()?, "role", "user")? {
                        messages.append(item)?
                    }
                }
            }
            result.set_item("session_messages", messages)?;
        }
        return Ok(Some(status));
    }
    snapshot.call1((result, rows))?;
    let status = runtime_receipt_status(
        result,
        rows.as_any(),
        runtime,
        unsettled.call1((metadata,))?.is_truthy()?,
        verify,
        steps,
    )?;
    let state = match status {
        "business_read_failed" => {
            publish!(result, exit_status: "failed", execution_state: "failed", error_code: status,
                error: read_error, output: read_message.call1((rows, ))?, reconciliation_required: false);
            "failed"
        }
        "partial" => {
            publish!(result, verified_operations: true, model_reconciliation_required: true,
                execution_state: status, exit_status: status, retryable: false, runtime_completed: false,
                reconciliation_required: true, failure_kind: "model_usage_unknown", failure_stage: "model",
                error: "模型计量待确认", output: "操作已完成，模型回复中断，无需重复提交。");
            "blocked"
        }
        "unknown" => {
            let notice = "执行或模型计量结果尚未确定，请核对原任务回执";
            let output = unknown_message.call1((result, rows, notice))?;
            publish!(result, exit_status: status, execution_state: status, reconciliation_required: true,
                needs_verification: true, retryable: false, error: notice, output: output);
            "blocked"
        }
        "waiting_user" => {
            waiting(result, rows, dict_field!(result, "tool_calls").cast()?)?;
            status
        }
        "running" => {
            publish!(result, exit_status: status, execution_state: status, output: "业务任务仍在执行，尚未完成。");
            status
        }
        _ => {
            let prompt = dict_field!(metadata, "waiting_input");
            if !prompt.is_truthy()? {
                return Ok(None);
            }
            let q = default_text(prompt.cast()?, "question", "请补充任务信息")?;
            publish!(result, exit_status: "waiting_user", execution_state: "waiting_user",
                needs_user_input: true, clarification_question: &q, output: q);
            "waiting_user"
        }
    };
    Ok(Some(state))
}

#[pyfunction]
fn publish_runtime_goal<'py>(
    result: &Row<'py>,
    rows: &Value<'py>,
    runtime: &str,
    report: &Row<'py>,
    reviewed: &Value<'py>,
    evidence: (Value<'py>, Value<'py>, Value<'py>, Value<'py>),
) -> PyResult<&'static str> {
    let (no_effect, withhold, read_message, incomplete) = &evidence;
    let coverage = result
        .get_item("goal_coverage")?
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("goal_coverage"))?
        .cast_into::<PyDict>()?;
    let plan = result.call_method1("pop", ("plan_unavailable", ""))?;
    let calls = dict_field!(result, "tool_calls").cast_into::<PyList>()?;
    let (status, verified) = runtime_goal_status(
        result, rows, &calls, runtime, &coverage, reviewed, no_effect,
    )?;
    let completed = runtime == "completed";
    Ok(match status {
        "partial" => {
            publish!(result, exit_status: status, execution_state: status, reconciliation_required: true,
                retryable: false, runtime_status: runtime, runtime_completed: false,
                error: "部分业务写入已确认，后续操作未完成，须核对原任务回执",
                output: "部分业务写入已确认，后续操作未完成；请核对原任务回执，勿重复提交。");
            "blocked"
        }
        "runtime_failure" => {
            let mut error = dict_field!(result, "error");
            if !error.is_truthy()? {
                error = intern!(result.py(), "本轮运行尚未完成，未确认任务完成")
                    .clone()
                    .into_any()
            }
            publish!(result, exit_status: if runtime.is_empty() { "failed" } else {runtime},
                execution_state: "failed", runtime_status: runtime, runtime_completed: false,
                error: error, output: "本轮运行尚未完成，未确认任务完成。");
            "failed"
        }
        "reply_failure" => {
            let missing = dict_field!(&coverage, "error_code");
            if missing.is_truthy()? {
                let error = dict_field!(&coverage, "errors").get_item(0)?;
                publish!(result, exit_status: &missing, execution_state: "failed", error: &error, output: error,
                    runtime_status: runtime, runtime_completed: true, error_code: missing, goal_response: "");
            } else {
                publish!(result, exit_status: "empty_reply", execution_state: "failed",
                    error: "模型轮次没有返回可交付的回复", output: "本轮未返回可交付的回复。",
                    runtime_status: runtime, runtime_completed: true);
            }
            "failed"
        }
        "attachment_evidence_missing" => {
            let message = dict_field!(&coverage, "errors").get_item(0)?;
            let args = PyDict::new(result.py());
            publish!(args, status: "blocked", error: &message);
            withhold.call((result,), Some(&args))?;
            publish!(result, error_code: status, goal_response: "", output: message);
            "blocked"
        }
        "business_read_failed" | "execution_receipt_missing" => {
            let message = if status == "business_read_failed" {
                read_message.call1((rows,))?
            } else {
                intern!(result.py(), "未取得完整的执行回执，任务未完成。")
                    .clone()
                    .into_any()
            };
            publish!(result, exit_status: "failed", execution_state: "failed", error: &message, output: message, error_code: status);
            "failed"
        }
        "goal_verification_required" => {
            let display =
                if plan.is_truthy()? && text(report, "error_code", "plan_delivery_unavailable")? {
                    &plan
                } else {
                    incomplete
                };
            let retry =
                text(report, "status", "needs_work")? || text(report, "status", "unavailable")?;
            publish!(result, exit_status: status, execution_state: "blocked",
                error: "已执行动作不等于整体目标完成，原任务目标仍需核对", output: display, goal_response: reviewed,
                verification_feedback: default_text(report, "feedback", "原始目标仍需逐项核对。")?, retryable: retry);
            "blocked"
        }
        "completed" => {
            let mode = coverage.as_any().get_item("mode")?.str()?;
            let business = mode.as_any().eq("business")?;
            result.set_item("goal_response", reviewed)?;
            if business && (!completed || !reviewed.call_method0("strip")?.is_truthy()?) {
                let error = result.call_method1("pop", ("error", ""))?;
                let code = result.call_method1("pop", ("error_code", ""))?;
                publish!(result, output: format!("已收到 {verified} 项成功的执行回执。"), runtime_error: error, runtime_error_code: code);
            }
            publish!(result, ok: true, exit_status: if business { "completed" } else { "reply_completed" }, execution_state: "completed",
                business_completed: business, reply_completed: mode.as_any().eq("reply")?, runtime_status: runtime, runtime_completed: completed);
            "completed"
        }
        _ => return Err(pyo3::exceptions::PyValueError::new_err(status)),
    })
}

// Preserve planning diagnostics even if the user paused the run after the
// budget was consumed. An active child or unresolved charge still owns the turn.
pub(crate) fn budget_message(code: &str) -> Option<&'static str> {
    Some(match code {
        "model_call_budget_exhausted" => "本轮模型调用次数已达上限，任务未完成。",
        "tool_call_budget_exhausted" => "本轮工具调用次数已达上限，任务未完成。",
        "tool_loop_detected" => "工具调用重复且结果无进展，任务已停止。",
        _ => return None,
    })
}

#[pyfunction]
pub(crate) fn runtime_budget_stop_reason(metadata: Option<&Row<'_>>) -> PyResult<String> {
    if let Some(metadata) = metadata {
        for key in ["tool_call_limit", "model_call_limit"] {
            if let Some(limit) = crate::verification::child(metadata, key)? {
                let reason = dict_field!(&limit, "reason");
                if let Ok(code) = reason.extract::<&str>() {
                    if budget_message(code).is_some() {
                        return Ok(code.into());
                    }
                }
            }
        }
    }
    Ok(String::new())
}

/// A loop stop can settle admitted effects independently of native turn completion.
fn loop_exit(
    budget: &str,
    runtime: &str,
    settled: bool,
    missing_items: bool,
    unknown: bool,
) -> bool {
    settled
        && budget == "tool_loop_detected"
        && !unknown
        && !missing_items
        && !matches!(runtime, "cancelled" | "paused")
}

#[pyfunction(signature=(result,status,runtime,budget,*,missing_items,missing_end,unknown,review_interrupted,recoverable,discovery_stopped,evidence))]
#[allow(clippy::too_many_arguments)]
fn settle_runtime_exit<'a, 'py>(
    result: &Row<'py>,
    mut status: &'a str,
    runtime: &'a str,
    budget: &str,
    missing_items: bool,
    missing_end: bool,
    unknown: bool,
    review_interrupted: bool,
    recoverable: bool,
    discovery_stopped: bool,
    evidence: (Value<'py>, Value<'py>, Value<'py>),
) -> PyResult<(&'a str, String)> {
    let (withhold, inventory, checkpoint) = evidence;
    let retract = |error: &str, preserve: bool| -> PyResult<()> {
        let args = PyDict::new(result.py());
        publish!(args, status: "blocked", error: error, preserve_artifacts: preserve);
        withhold.call((result,), Some(&args))?;
        Ok(())
    };
    const FENCE: &str = "runtime_event_reconciliation_required";
    if missing_items {
        retract(
            "原生条目完成回执缺失，已保留原任务及业务回执；不得重复执行未知效果。",
            false,
        )?;
        publish!(result, native_item_completion_missing: true, error_code: FENCE);
    }
    let closed = missing_end
        && loop_exit(budget, runtime, discovery_stopped, missing_items, unknown)
        && (text(result, "settled_tool_effects", "completed")?
            || text(result, "settled_tool_effects", "not_started")?)
        && !dict_field!(result, "reconciliation_required").is_truthy()?;
    if missing_end && !closed && (unknown || !matches!(runtime, "cancelled" | "paused")) {
        let code = default_text(result, "error_code", "xiaox_native_stream_incomplete")?;
        retract(
            "原生轮次终态缺失，原任务与回执已保留；不得重复执行未知效果。",
            !budget.is_empty(),
        )?;
        publish!(result, native_failure_code: code, error_code: FENCE);
    }
    let mut pending = String::new();
    if text(result, "error_code", FENCE)? {
        status = "blocked";
        publish!(result, ok:false, business_completed:false, reply_completed:false, runtime_completed:false,
            execution_state:"unknown", exit_status:"unknown", reconciliation_required:true, retryable:false);
    } else if review_interrupted && text(result, "exit_status", "goal_verification_required")? {
        publish!(result, retryable:true, verification_state:"pending", error_code:"goal_verification_interrupted",
            error:"独立核验中断，原执行结果与核验检查点已保留");
    }
    let unresolved = dict_field!(result, "reconciliation_required").is_truthy()?;
    if recoverable && !unresolved && matches!(runtime, "failed" | "interrupted") {
        let (ready, job): (bool, Value<'_>) = inventory.call0()?.extract()?;
        if ready
            || default_text(result, "error_code", "")?
                .to_string_lossy()
                .starts_with("goal_inventory_")
        {
            status = "blocked";
            publish!(result, ok:false, business_completed:false, reply_completed:false, runtime_completed:false,
                execution_state: status, exit_status:"goal_inventory_required", retryable:ready,
                resume_required:ready, inventory_state:job.call_method1("get", ("state", "blocked"))?);
            if ready {
                publish!(result, error_code:"goal_inventory_interrupted", error:"执行前目标核验中断，原任务和已结算响应已保留");
            }
        }
    } else if recoverable
        && unresolved
        && !missing_items
        && !missing_end
        && matches!(runtime, "interrupted" | "failed" | "completed")
        && !text(result, "error_code", FENCE)?
    {
        let (request, exhausted): (String, bool) = checkpoint.call0()?.extract()?;
        if exhausted {
            let message = "原任务已达到核验恢复次数上限，原模型计量仍需核对。";
            publish!(result, error_code:"model_checkpoint_retries_exhausted", error:message, output:message);
        } else {
            pending = request;
        }
    }
    status = project_runtime_stop(result, status, runtime, budget, &pending, closed)?;
    Ok((status, pending))
}

#[pyfunction]
fn project_runtime_stop<'a>(
    result: &Row<'_>,
    mut status: &'a str,
    runtime: &'a str,
    budget: &str,
    pending: &str,
    discovery_stopped: bool,
) -> PyResult<&'a str> {
    let unresolved = dict_field!(result, "reconciliation_required").is_truthy()?;
    let settled =
        pending.is_empty() && !unresolved && !matches!(status, "running" | "waiting_user");
    if !pending.is_empty() {
        status = "blocked";
        let message = "等待原模型请求的终态与计量回执。";
        publish!(result, execution_state: status, exit_status: "model_receipt_pending", error_code: "model_receipt_pending",
            pending_model_checkpoint: pending, reconciliation_required: false, needs_verification: false,
            retryable: false, resume_required: false, runtime_completed: false, error: message, output: message);
    } else if discovery_stopped && settled && budget == "tool_loop_detected" {
        let done = text(result, "settled_tool_effects", "completed")?;
        let state = if done { "partial" } else { "not_started" };
        let message = if done {
            "已完成的工具调用保留原回执。请沿原任务补齐剩余目标。"
        } else {
            "本轮未派发业务操作，可沿原任务继续。"
        };
        publish!(result, ok:false, business_completed:false, reply_completed:false, runtime_completed:false,
            execution_state:state, exit_status:budget, error_code:budget, planning_stop_reason:budget,
            retryable:true, resume_required:true, error:message, output:message);
        return Ok("blocked");
    }
    if let Some(message) = budget_message(budget) {
        result.set_item("planning_stop_reason", budget)?;
        if settled {
            status = "failed";
            publish!(result, ok: false, business_completed: false, reply_completed: false, runtime_completed: false,
                exit_status: budget, execution_state: status, error: format!("{message}已确认的业务回执与产物保留待核对。"),
                output: message, error_code: budget);
        }
    }
    let code = dict_field!(result, "error_code");
    let invalid_gap = code.eq(intern!(result.py(), "goal_verification_invalid_gap"))?;
    if matches!(runtime, "cancelled" | "paused") {
        status = runtime;
        publish!(result, ok: false, business_completed: false, exit_status: status, execution_state: status, runtime_completed: false);
    } else if (settled && code.is_truthy()? && code.str()?.to_string_lossy().starts_with("react_"))
        || invalid_gap
    {
        status = "blocked";
        if !invalid_gap {
            let message = default_text(result, "error", "原任务恢复未完成，执行回执已保留")?;
            publish!(result, runtime_completed: false, output: message);
        }
        publish!(result, ok: false, business_completed: false, reply_completed: false, exit_status: code, execution_state: status, retryable: false);
    }
    Ok(status)
}

native_functions!(pub(super) register;
    runtime_budget_stop_reason, project_runtime_stop, settle_runtime_exit,
    project_runtime_receipts, publish_runtime_goal,
);
