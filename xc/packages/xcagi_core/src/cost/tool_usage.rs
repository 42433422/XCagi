//! Post the original charge before checking admission, as in Codex RolloutBudget.
//! A refund is a separate receipt, never a negative debit.
use super::*;
use crate::{
    memory_graph::object,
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

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(post_usage, m)?)?;
    m.add_function(wrap_pyfunction!(post_wallet, m)?)?;
    m.add_function(wrap_pyfunction!(tool_debit, m)?)?;
    m.add_function(wrap_pyfunction!(post_tool_refund, m)?)?;
    m.add_function(wrap_pyfunction!(recoverable_tool_refund, m)?)
}
