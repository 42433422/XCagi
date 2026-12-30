//! Post the original charge before checking admission, as in Codex RolloutBudget.
//! A refund is a separate receipt, never a negative debit.
use super::*;
use crate::{
    memory_graph::object,
    runtime_receipts::attr,
    verification::{flag, text},
};

/// Use the ledger's unrestricted integer arithmetic and reuse its field names.
macro_rules! credit {
    ($meta:expr, $key:literal, $amount:expr) => {{
        let key = intern!($meta.py(), $key);
        let current = $meta.get_item(key)?.unwrap_or_else(|| zero($meta.py()));
        $meta.set_item(key, integer(&current)?.add($amount)?)?;
    }};
}

#[pyfunction]
fn post_usage(meta: &Row<'_>, entry: &Row<'_>, model: bool) -> PyResult<()> {
    let py = meta.py();
    let units = || integer(&dict_field!(entry, "cost_units"));
    let status = if model {
        credit!(meta, "model_usage_entry_count", 1);
        credit!(meta, "model_usage_cost_units_total", units()?);
        intern!(py, "model_usage_ledger_status")
    } else {
        credit!(meta, "tool_usage_entry_count", 1);
        credit!(meta, "tool_usage_cost_units_total", units()?);
        intern!(py, "tool_usage_ledger_status")
    };
    meta.set_item(status, intern!(py, "recorded"))
}

#[pyfunction]
fn post_wallet(meta: &Row<'_>, wallet: &Row<'_>) -> PyResult<()> {
    let py = meta.py();
    if let Some(units) = wallet.get_item(intern!(py, "balance_after_units"))? {
        meta.set_item(intern!(py, "model_wallet_balance_units"), &units)?;
        meta.set_item(intern!(py, "ai_wallet_balance_units"), units)?;
    }
    if let Some(yuan) = wallet.get_item(intern!(py, "balance_after_yuan"))? {
        meta.set_item(intern!(py, "model_wallet_balance_yuan"), &yuan)?;
        meta.set_item(intern!(py, "ai_wallet_balance_yuan"), yuan)?;
    }
    Ok(())
}

/// Record the receipt even when the wallet forbids another invocation.
#[pyfunction]
fn tool_debit<'p>(
    meta: &Row<'p>,
    call: &Row<'p>,
    entry: &Row<'p>,
    counted: bool,
    status: &str,
) -> PyResult<(bool, bool, &'static str, &'static str, Row<'p>)> {
    let py = meta.py();
    let recorded = intern!(py, "recorded");
    let ledger = object!(py, entry; usage_id,usage_key,entry_type;status:recorded);
    call.set_item(intern!(py, "usage_ledger"), ledger)?;
    let wallet = child(entry, "wallet_debit")?.unwrap_or_else(|| PyDict::new(py));
    if !wallet.is_empty() {
        call.set_item(intern!(py, "wallet_debit"), &wallet)?;
    }
    for key in [intern!(py, "billing_status"), intern!(py, "billing_source")] {
        call.set_item(key, entry.get_item(key)?)?;
    }
    if counted {
        meta.set_item(intern!(py, "tool_usage_ledger_status"), recorded)?;
    } else {
        post_usage(meta, entry, false)?;
    }
    let payload = object!(py,entry;usage_id,cost_units,billing_status,billing_source;
        wallet_debit:&wallet,source:intern!(py,"agent_orchestrator.tool_call"));
    let allow = |event, message| (true, false, event, message);
    let deny = |event, message| (false, false, event, message);
    let stop = |event, message| (false, true, event, message);
    let (ok, halt, event, message) = match status {
        _ if dict_field!(entry, "refund").is_truthy()? => stop(
            "billing.refund_exists",
            "AI tool usage has a refund receipt",
        ),
        "debited" => {
            post_wallet(meta, &wallet)?;
            allow("billing.debited", "工具调用用量已从 AI 钱包扣减")
        }
        "metered" if text(&wallet, "status", "audit_only")? => {
            allow("billing.recorded", "工具调用用量已写入 AI 账本")
        }
        "insufficient_balance" => {
            post_wallet(meta, &wallet)?;
            deny(
                "billing.insufficient_balance",
                "AI tool wallet balance insufficient",
            )
        }
        "market_debit_failed" => deny("billing.debit_failed", "AI tool market wallet debit failed"),
        "market_debit_pending" => stop(
            "billing.debit_failed",
            "AI tool market wallet debit pending reconciliation",
        ),
        _ => stop(
            "billing.debit_unconfirmed",
            "AI tool wallet debit unconfirmed",
        ),
    };
    Ok((ok, halt, event, message, payload))
}

#[pyfunction]
fn post_tool_refund(
    meta: &Row<'_>,
    refund: &Row<'_>,
    count: bool,
    status: &str,
) -> PyResult<&'static str> {
    if count {
        let raw = dict_field!(refund, "status");
        raw.hash()?;
        if !matches!(
            raw.extract::<&str>(),
            Ok("failed" | "debit_pending" | "usage_not_found")
        ) {
            credit!(meta, "tool_usage_refund_count", 1);
        }
    }
    if status == "refunded" {
        let units = integer(&dict_field!(refund, "cost_units"))?;
        credit!(meta, "tool_usage_refund_cost_units_total", units);
    }
    meta.set_item(intern!(meta.py(), "tool_usage_refund_status"), status)?;
    Ok(match status {
        "refunded" => "billing.refunded",
        "refund_pending" | "debit_pending" => "billing.refund_pending",
        "failed" | "usage_not_found" => "billing.refund_failed",
        _ => "billing.refund_recorded",
    })
}

#[pyfunction]
fn recoverable_tool_refund(call: &Obj<'_>, key: &str) -> PyResult<bool> {
    let py = call.py();
    let meta = call
        .getattr(intern!(py, "metadata"))?
        .cast_into::<PyDict>()?;
    let Some(refund) = child(&meta, "wallet_refund")? else {
        return Ok(false);
    };
    let state = dict_field!(&refund, "status");
    state.hash()?;
    if !matches!(
        state.extract::<&str>(),
        Ok("failed" | "refund_pending" | "debit_pending" | "usage_not_found")
    ) {
        return Ok(false);
    }
    let Some(usage) = child(&meta, "usage_ledger")? else {
        return Ok(false);
    };
    if !text(&usage, "usage_key", key)? || !call.getattr("status")?.eq("failed")? {
        return Ok(false);
    }
    let output = call.getattr("output")?.cast_into::<PyDict>()?;
    Ok(flag(&output, "success", false)? && !text(&output, "error_code", "tool_billing_blocked")?)
}

fn token(row: &Row<'_>, key: &str) -> PyResult<String> {
    match row.get_item(key)? {
        Some(value) if value.is_truthy()? => Ok(value.str()?.to_str()?.into()),
        _ => Ok(String::new()),
    }
}

fn fields<'p>(call: &Obj<'p>, payload: &Row<'p>) -> PyResult<()> {
    for key in ["call_id", "tool_id", "action"] {
        payload.set_item(key, call.getattr(key)?)?;
    }
    Ok(())
}

// As in Codex goal accounting, charge only the delta for this identity.
// A replay must still obtain the authoritative receipt before execution.
#[pyfunction]
fn settle_tool_debit<'p>(
    run: &Obj<'p>,
    call: &Obj<'p>,
    key: &str,
    record: &Obj<'p>,
    tenant_error: &Obj<'p>,
    recoverable: &Obj<'p>,
) -> PyResult<bool> {
    let py = run.py();
    let detail = attr!(call, "metadata").cast_into::<PyDict>()?;
    let units = attr!(call, "cost_units");
    if units.le(0)? {
        detail.set_item(
            "usage_ledger",
            object!(py; status:"not_required",cost_units:0),
        )?;
        return Ok(true);
    }
    let accounted = match child(&detail, "usage_ledger")? {
        Some(row) => {
            dict_field!(&row, "usage_key").eq(key)?
                && (dict_field!(&row, "status").eq("recorded")? || flag(&row, "counted", true)?)
        }
        None => false,
    };
    let entry = record.call1((run, call, key));
    let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
    let tenant_message;
    let mut failure = None;
    let (allowed, stop, event, message, payload) = match entry {
        Ok(value) => {
            let row = value.cast_into::<PyDict>()?;
            let status = token(&row, "billing_status")?;
            let result = tool_debit(&meta, &detail, &row, accounted, &status)?;
            fields(call, &result.4)?;
            result
        }
        Err(err) if err.is_instance(py, tenant_error) => {
            detail.set_item("billing_status", "tenant_budget_exceeded")?;
            detail.set_item("usage_ledger", object!(py; status:"denied", usage_key:key))?;
            tenant_message = err.value(py).str()?;
            let data = object!(py;call_id:attr!(call,"call_id"));
            (
                false,
                true,
                "billing.tenant_budget_exceeded",
                tenant_message.to_str()?,
                data,
            )
        }
        Err(err) if err.is_instance(py, recoverable) => {
            let receipt = object!(py;status:"failed",usage_key:key,counted:accounted);
            detail.set_item("usage_ledger", receipt)?;
            detail.set_item("billing_status", "ledger_write_failed")?;
            meta.set_item("tool_usage_ledger_status", "failed")?;
            failure = Some("AI tool usage ledger unavailable");
            let data = PyDict::new(py);
            fields(call, &data)?;
            data.set_item("cost_units", units)?;
            data.set_item("error", err.value(py).str()?)?;
            (
                false,
                true,
                "billing.record_failed",
                "工具调用用量账本写入失败",
                data,
            )
        }
        Err(err) => return Err(err),
    };
    if !allowed {
        run.setattr("status", "failed")?;
        run.setattr("error", failure.unwrap_or(message))?;
        if stop {
            meta.set_item("non_retryable", true)?;
        }
    }
    run.call_method1("add_event", (event, message, payload))?;
    Ok(allowed)
}

#[pyfunction]
fn settle_tool_refund<'p>(
    run: &Obj<'p>,
    call: &Obj<'p>,
    reason: &Obj<'p>,
    refund: &Obj<'p>,
    recoverable: &Obj<'p>,
) -> PyResult<()> {
    let py = run.py();
    let detail = attr!(call, "metadata").cast_into::<PyDict>()?;
    let Some(ledger) = child(&detail, "usage_ledger")? else {
        return Ok(());
    };
    let key = token(&ledger, "usage_key")?;
    let prior = child(&detail, "wallet_refund")?.unwrap_or_else(|| PyDict::new(py));
    let state = token(&prior, "status")?;
    if key.is_empty()
        || matches!(
            state.as_str(),
            "refunded" | "not_charged" | "audit_only" | "not_required"
        )
    {
        return Ok(());
    }
    let result = refund.call1((&key, reason));
    let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
    let payload = PyDict::new(py);
    let (event, message) = match result {
        Err(err) if err.is_instance(py, recoverable) => {
            if matches!(
                state.as_str(),
                "failed" | "refund_pending" | "debit_pending"
            ) {
                return Ok(());
            }
            let error = err.value(py).str()?;
            detail.set_item("wallet_refund", object!(py;status:"failed",message:&error))?;
            meta.set_item("tool_usage_refund_status", "failed")?;
            fields(call, &payload)?;
            payload.set_item("usage_key", &key)?;
            payload.set_item("error", error)?;
            ("billing.refund_failed", "工具调用失败补偿记录失败")
        }
        Err(err) => return Err(err),
        Ok(value) => {
            let entry = value.cast_into::<PyDict>()?;
            let row = match child(&entry, "refund")? {
                Some(row) if !row.is_empty() => row,
                _ => {
                    let code = token(&entry, "refund_status")?;
                    object!(py;status:if code.is_empty() {"failed"} else {&code})
                }
            };
            if row.eq(&prior)? {
                return Ok(());
            }
            detail.set_item("wallet_refund", &row)?;
            let status = token(&row, "status")?;
            let event = post_tool_refund(&meta, &row, state != "refund_pending", &status)?;
            post_wallet(&meta, &row)?;
            fields(call, &payload)?;
            payload.set_item("usage_key", &key)?;
            payload.set_item("refund_status", status)?;
            payload.set_item("cost_units", dict_field!(&row, "cost_units"))?;
            payload.set_item("wallet_refund", &row)?;
            (event, "工具调用失败已记录补偿")
        }
    };
    run.call_method1("add_event", (event, message, payload))?;
    Ok(())
}

#[pyfunction]
fn refresh_tool_totals(run: &Obj<'_>) -> PyResult<()> {
    let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
    let calls = attr!(run, "tool_calls");
    meta.set_item("tool_call_count", calls.len()?)?;
    let mut total = zero(run.py());
    for item in calls.try_iter()? {
        let call = item?;
        total = total.add(integer(&attr!(call, "cost_units"))?)?;
    }
    meta.set_item("cost_units_total", total)?;
    super::refresh_ai_cost(&meta)
}

#[pyfunction]
fn project_tool_totals(meta: &Row<'_>, output: &Row<'_>) -> PyResult<()> {
    for (count, units, state) in [
        (
            "tool_usage_entry_count",
            "tool_usage_cost_units_total",
            "tool_usage_ledger_status",
        ),
        (
            "tool_usage_refund_count",
            "tool_usage_refund_cost_units_total",
            "tool_usage_refund_status",
        ),
    ] {
        if meta.contains(count)? || (state == "tool_usage_refund_status" && meta.contains(state)?) {
            for key in [count, units] {
                output.set_item(key, meta.get_item(key)?.unwrap_or_else(|| zero(meta.py())))?;
            }
            output.set_item(
                state,
                meta.get_item(state)?
                    .unwrap_or_else(|| intern!(meta.py(), "").clone().into_any()),
            )?;
        }
    }
    output.set_item(
        USED,
        meta.get_item(USED)?.unwrap_or_else(|| zero(meta.py())),
    )
}

native_functions!(pub(super) register;
    post_usage, post_wallet, tool_debit, post_tool_refund, recoverable_tool_refund,
    settle_tool_debit, settle_tool_refund, refresh_tool_totals, project_tool_totals,
);
