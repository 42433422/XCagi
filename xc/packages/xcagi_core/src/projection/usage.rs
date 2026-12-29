//! Codex separates the observed response from the per-turn usage record.
//! XCAGI also correlates replays and late settlements by physical call ID.
use crate::{memory_graph::object, verification::child};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList, PyTuple},
};
use std::collections::HashSet;

type Row<'p> = Bound<'p, PyDict>;

#[pyfunction]
fn model_trace_sources<'p>(
    rows: &Bound<'p, PyAny>,
    fields: &Bound<'p, PyTuple>,
) -> PyResult<Vec<Row<'p>>> {
    let mut seen = HashSet::new();
    let mut result = Vec::new();
    for item in rows.try_iter()? {
        let item = item?.cast_into::<PyDict>()?;
        let mut explicit = false;
        for key in ["_xcagi_trace", "llm_trace", "llmTrace", "model_trace"] {
            if let Some(trace) = child(&item, key)? {
                explicit |= !trace.is_empty();
                if seen.insert(trace.as_ptr()) {
                    result.push(trace);
                }
            }
        }
        if explicit {
            continue;
        }
        let Some(usage) = child(&item, "usage")? else {
            continue;
        };
        if !(dict_field!(&item, "model").is_truthy()?
            || dict_field!(&item, "provider").is_truthy()?
            || dict_field!(&item, "provider_id").is_truthy()?)
        {
            continue;
        }
        let trace = object!(rows.py(),item;provider_id,provider,model;
            prompt_tokens:usage.get_item("prompt_tokens")?.or(usage.get_item("input_tokens")?),
            completion_tokens:usage.get_item("completion_tokens")?.or(usage.get_item("output_tokens")?),
            total_tokens:usage.get_item("total_tokens")?);
        for key in fields.iter() {
            if let Some(value) = item.get_item(&key)? {
                trace.set_item(key, value)?;
            }
        }
        result.push(trace);
    }
    Ok(result)
}

// Keep the index local to one append. Notify after each accepted transition,
// before the next merge, so the wallet receipt is visible to replay checks.
#[pyfunction]
fn merge_model_calls<'p>(
    existing: &Bound<'p, PyList>,
    incoming: &Bound<'p, PyAny>,
    merge: &Bound<'p, PyAny>,
    observe: Option<&Bound<'p, PyAny>>,
) -> PyResult<()> {
    let py = existing.py();
    let id = intern!(py, "call_id");
    let status = intern!(py, "status");
    let indices = PyDict::new(py);
    for (index, call) in existing.iter().enumerate() {
        indices.set_item(call.getattr(id)?, index)?;
    }
    for item in incoming.try_iter()? {
        let mut call = item?;
        let key = call.getattr(id)?;
        if let Some(index) = indices.get_item(&key)? {
            let index = index.extract::<usize>()?;
            let old = existing.get_item(index)?;
            call = merge.call1((&old, call))?;
            if call.is(&old) {
                continue;
            }
            existing.set_item(index, &call)?;
            if observe.is_some()
                && old.getattr(status)?.eq("completed")?
                && call.getattr(status)?.eq("completed")?
            {
                continue;
            }
        } else {
            indices.set_item(key, existing.len())?;
            existing.append(&call)?;
        }
        if let Some(notify) = observe {
            notify.call1((call,))?;
        }
    }
    Ok(())
}

#[pyfunction]
fn model_debit(
    meta: &Row<'_>,
    wallet: &Row<'_>,
    status: &str,
) -> PyResult<(bool, &'static str, &'static str)> {
    let units = "model_wallet_balance_units";
    Ok(match status {
        "debited" => {
            for (key, source) in [
                (units, "balance_after_units"),
                ("model_wallet_balance_yuan", "balance_after_yuan"),
            ] {
                if let Some(value) = wallet.get_item(source)? {
                    meta.set_item(key, value)?;
                }
            }
            (true, "billing.debited", "LLM 用量已从模型钱包扣减")
        }
        "insufficient_balance" => {
            meta.set_item(
                units,
                wallet.call_method1("get", ("balance_after_units", 0))?,
            )?;
            (
                false,
                "billing.insufficient_balance",
                "AI wallet balance insufficient",
            )
        }
        "market_debit_failed" => (
            false,
            "billing.debit_failed",
            "AI market wallet debit failed",
        ),
        _ => (true, "billing.recorded", "LLM 用量已写入模型账本"),
    })
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(model_trace_sources, m)?)?;
    m.add_function(wrap_pyfunction!(merge_model_calls, m)?)?;
    m.add_function(wrap_pyfunction!(model_debit, m)?)
}
