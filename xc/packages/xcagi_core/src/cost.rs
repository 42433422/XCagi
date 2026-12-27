//! Codex rollout_budget.rs posts consumed usage before enforcing the remaining
//! allowance. XCAGI receipts use exact integer units, including values beyond
//! machine widths. Keep arithmetic on the original integer protocol throughout.
use crate::verification::{child, Row};
use pyo3::{
    exceptions::{PyOverflowError, PyValueError},
    intern,
    prelude::*,
    types::{PyDict, PyFloat, PyInt, PyList, PyString, PyTuple},
};
use std::collections::BTreeSet;
type Obj<'p> = Bound<'p, PyAny>;
const LIMITS: [&str; 4] = [
    "ai_cost_budget_units",
    "cost_budget_units",
    "max_ai_cost_units",
    "budget_units",
];
const INVALID: &str = "ai_cost_budget_invalid_fields";
const USED: &str = "ai_cost_units_total";

fn zero(py: Python<'_>) -> Obj<'_> {
    0i32.into_pyobject(py).unwrap().into_any()
}

#[pyfunction]
fn parse_cost_units<'p>(value: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if value.is_exact_instance_of::<PyInt>() {
        return Ok(value.ge(0)?.then(|| value.clone()));
    }
    let py = value.py();
    let float = value.is_exact_instance_of::<PyFloat>();
    if !float && !value.is_exact_instance_of::<PyString>() {
        return Ok(None);
    }
    match py.get_type::<PyInt>().call1((value,)) {
        Ok(v) => Ok((v.ge(0)? && (!float || value.eq(&v)?)).then_some(v)),
        Err(e)
            if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyOverflowError>(py) =>
        {
            Ok(None)
        }
        Err(e) => Err(e),
    }
}

#[derive(Default)]
struct Cap<'p> {
    limit: Option<Obj<'p>>,
    invalid: BTreeSet<&'static str>,
}
impl<'p> Cap<'p> {
    fn tighten(&mut self, row: &Row<'p>) -> PyResult<()> {
        for key in LIMITS {
            let Some(v) = row.get_item(key)?.filter(|v| !v.is_none()) else {
                continue;
            };
            let amount = parse_cost_units(&v)?.unwrap_or_else(|| {
                self.invalid.insert(key);
                zero(row.py())
            });
            if match &self.limit {
                Some(n) => amount.lt(n)?,
                None => true,
            } {
                self.limit = Some(amount);
            }
        }
        Ok(())
    }
    fn include(&mut self, sources: &Bound<'p, PyTuple>) -> PyResult<()> {
        for value in sources.iter() {
            if let Ok(row) = value.cast::<PyDict>() {
                self.tighten(row)?;
            }
        }
        Ok(())
    }
}

#[pyfunction(signature=(*sources))]
fn extract_ai_cost_budget_units<'p>(sources: &Bound<'p, PyTuple>) -> PyResult<Option<Obj<'p>>> {
    let mut cap = Cap::default();
    cap.include(sources)?;
    Ok(cap.limit)
}

fn total<'p>(meta: &Row<'p>) -> PyResult<Option<Obj<'p>>> {
    match meta.get_item(USED)? {
        Some(v) => parse_cost_units(&v),
        None => Ok(Some(zero(meta.py()))),
    }
}

fn remaining<'p>(limit: &Obj<'p>, amount: &Obj<'p>) -> PyResult<Obj<'p>> {
    if limit.gt(amount)? {
        limit.sub(amount)
    } else {
        Ok(zero(limit.py()))
    }
}

struct Budget<'p> {
    limit: Obj<'p>,
    current: Option<Obj<'p>>,
    left: Obj<'p>,
    invalid: Vec<String>,
}

// Preview and commit inspect the same persisted errors and the tightest cap.
fn budget<'p>(
    meta: &Row<'p>,
    sources: Option<&Bound<'p, PyTuple>>,
) -> PyResult<Option<Budget<'p>>> {
    let py = meta.py();
    let mut cap = Cap::default();
    cap.tighten(meta)?;
    if let Some(rows) = sources {
        cap.include(rows)?;
    }
    let Some(limit) = cap.limit else {
        return Ok(None);
    };
    let current = total(meta)?;
    let left = match &current {
        Some(n) => remaining(&limit, n)?,
        None => zero(py),
    };
    let mut bad: BTreeSet<String> = cap.invalid.into_iter().map(str::to_owned).collect();
    if let Some(retained) = meta.get_item(INVALID)? {
        if let Ok(items) = retained.cast::<PyList>() {
            for item in items.iter() {
                bad.insert(
                    item.extract::<&str>()
                        .ok()
                        .filter(|s| !s.is_empty())
                        .unwrap_or(INVALID)
                        .into(),
                );
            }
        } else {
            bad.insert(INVALID.into());
        }
    }
    Ok(Some(Budget {
        limit,
        current,
        left,
        invalid: bad.into_iter().collect(),
    }))
}

#[pyfunction]
#[pyo3(signature=(meta,sources=None))]
fn commit_budget<'p>(meta: &Row<'p>, sources: Option<&Bound<'p, PyTuple>>) -> PyResult<()> {
    let Some(Budget {
        limit,
        current,
        left,
        invalid,
    }) = budget(meta, sources)?
    else {
        return Ok(());
    };
    let py = meta.py();
    let exceeded = match current {
        Some(v) => v.gt(&limit)?,
        None => true,
    };
    if !invalid.is_empty() {
        meta.set_item(INVALID, &invalid)?;
    }
    meta.set_item(LIMITS[0], limit)?;
    meta.set_item(
        "ai_cost_budget_remaining_units",
        if invalid.is_empty() { left } else { zero(py) },
    )?;
    meta.set_item("ai_cost_budget_exceeded", exceeded || !invalid.is_empty())?;
    Ok(())
}

#[pyfunction]
fn assess_budget<'p>(
    meta: &Row<'p>,
    additional: &Obj<'p>,
    scope: &Obj<'p>,
) -> PyResult<Option<Row<'p>>> {
    let Some(Budget {
        limit,
        current,
        left,
        mut invalid,
    }) = budget(meta, None)?
    else {
        return Ok(None);
    };
    let py = meta.py();
    let extra = parse_cost_units(additional)?;
    if current.is_none() {
        invalid.push(USED.into());
    }
    if extra.is_none() {
        invalid.push("additional_cost_units".into());
    }
    let projected = match (&current, &extra) {
        (Some(a), Some(b)) => Some(a.add(b)?),
        _ => None,
    };
    if let Some(cost) = &projected {
        if invalid.is_empty() && cost.le(&limit)? {
            return Ok(None);
        }
    }
    let result = PyDict::new(py);
    let (code, msg) = if invalid.is_empty() {
        ("ai_cost_budget_exceeded", "AI cost budget exceeded")
    } else {
        ("ai_cost_budget_invalid", "AI cost budget is invalid")
    };
    result.set_item("error_code", code)?;
    result.set_item("message", msg)?;
    result.set_item(
        "scope",
        if scope.is_truthy()? {
            scope.str()?
        } else {
            intern!(py, "").clone()
        },
    )?;
    result.set_item("budget_units", limit)?;
    result.set_item("current_units", current)?;
    result.set_item("additional_cost_units", extra)?;
    result.set_item("projected_units", projected)?;
    result.set_item("remaining_units", left)?;
    if !invalid.is_empty() {
        result.set_item("invalid_fields", invalid)?;
    }
    Ok(Some(result))
}

#[pyfunction]
fn child_cost_units<'p>(child: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let py = child.py();
    let Some(reported) = total(child.getattr(intern!(py, "metadata"))?.cast()?)? else {
        return Ok(None);
    };
    let mut recorded = zero(py);
    for key in [intern!(py, "tool_calls"), intern!(py, "llm_calls")] {
        for call in child.getattr(key)?.try_iter()? {
            let Some(n) = parse_cost_units(&call?.getattr(intern!(py, "cost_units"))?)? else {
                return Ok(None);
            };
            recorded = recorded.add(n)?;
        }
    }
    Ok(Some(if reported.ge(&recorded)? {
        reported
    } else {
        recorded
    }))
}

fn integer<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    if value.is_exact_instance_of::<PyInt>() {
        Ok(value.clone())
    } else if value.is_truthy()? {
        value.py().get_type::<PyInt>().call1((value,))
    } else {
        Ok(zero(value.py()))
    }
}

fn posted<'p>(row: &Row<'p>, name: &str) -> PyResult<Obj<'p>> {
    match row.get_item(name)? {
        Some(v) => integer(&v),
        None => Ok(zero(row.py())),
    }
}

// A late provider settlement may fill an earlier observation. Recompute the
// display totals from the deduplicated original calls, never from event count.
#[pyfunction]
fn recorded_llm_usage<'p>(call: &Obj<'p>) -> PyResult<Option<Row<'p>>> {
    let py = call.py();
    let Some(row) = child(
        call.getattr(intern!(py, "metadata"))?.cast()?,
        "usage_ledger",
    )?
    else {
        return Ok(None);
    };
    Ok((dict_field!(&row, "status").eq(intern!(py, "recorded"))?
        && dict_field!(&row, "usage_id").is_truthy()?
        && dict_field!(&row, "usage_key").is_truthy()?)
    .then_some(row))
}

#[pyfunction]
fn refresh_ai_cost(meta: &Row<'_>) -> PyResult<()> {
    meta.set_item(
        USED,
        posted(meta, "cost_units_total")?.add(posted(meta, "llm_cost_units_total")?)?,
    )
}

#[pyfunction]
fn refresh_llm_totals(run: &Obj<'_>) -> PyResult<()> {
    let py = run.py();
    let meta = run
        .getattr(intern!(py, "metadata"))?
        .cast_into::<PyDict>()?;
    let calls = run.getattr(intern!(py, "llm_calls"))?;
    let fields = [
        (intern!(py, "prompt_tokens"), "llm_prompt_tokens_total"),
        (
            intern!(py, "completion_tokens"),
            "llm_completion_tokens_total",
        ),
        (intern!(py, "total_tokens"), "llm_token_total"),
        (intern!(py, "cost_units"), "llm_cost_units_total"),
    ];
    let mut sums = fields.map(|_| zero(py));
    let mut entries = 0usize;
    let mut charge = zero(py);
    meta.set_item("llm_call_count", calls.len()?)?;
    for call in calls.try_iter()? {
        let call = call?;
        for ((key, _), sum) in fields.iter().zip(&mut sums) {
            *sum = sum.add(integer(&call.getattr(*key)?)?)?;
        }
        if let Some(receipt) = recorded_llm_usage(&call)? {
            entries += 1;
            charge = charge.add(integer(
                &receipt
                    .get_item("cost_units")?
                    .unwrap_or(call.getattr(intern!(py, "cost_units"))?),
            )?)?;
        }
    }
    for ((_, name), sum) in fields.iter().zip(sums) {
        meta.set_item(name, sum)?;
    }
    refresh_ai_cost(&meta)?;
    if calls.is_truthy()? {
        let last = calls.get_item(-1)?;
        let provider = last.getattr("provider")?;
        meta.set_item(
            "llm_provider",
            if provider.is_truthy()? {
                provider
            } else {
                last.getattr("provider_id")?
            },
        )?;
        meta.set_item("llm_model", last.getattr("model")?)?;
    }
    if entries > 0
        || meta.contains("model_usage_entry_count")?
        || meta.contains("model_usage_cost_units_total")?
    {
        meta.set_item("model_usage_entry_count", entries)?;
        meta.set_item("model_usage_cost_units_total", charge)?;
    }
    Ok(())
}

/// Charge each original child only for the increase since its previous read.
/// A final receipt releases the entire reservation even if the charge is zero.
#[pyfunction]
fn settle_child_cost<'p>(meta: &Row<'p>, call: &Row<'p>, receipt: &Row<'p>) -> PyResult<bool> {
    let amount = receipt.get_item(USED)?.unwrap_or_else(|| zero(meta.py()));
    if !amount.is_exact_instance_of::<PyInt>() || amount.lt(0)? {
        return Ok(false);
    }
    let accounted = posted(call, "accounted_cost_units")?;
    let delta = remaining(&amount, &accounted)?;
    let reserve = posted(call, "reservation_units")?;
    let state = dict_field!(call, "state");
    let release = if matches!(
        state.extract::<&str>(),
        Ok("completed" | "failed" | "cancelled" | "rejected" | "blocked")
    ) {
        call.set_item("reservation_state", "settled")?;
        &reserve
    } else if reserve.lt(&delta)? {
        &reserve
    } else {
        &delta
    };
    call.set_item("reservation_units", reserve.sub(release)?)?;
    call.set_item("accounted_cost_units", accounted.add(&delta)?)?;
    meta.set_item(
        "reserved_cost_units",
        remaining(&posted(meta, "reserved_cost_units")?, release)?,
    )?;
    meta.set_item(USED, posted(meta, USED)?.add(delta)?)?;
    commit_budget(meta, None)?;
    Ok(true)
}

#[pyfunction]
fn parent_headroom<'p>(meta: &Row<'p>, key: &str, multiplier: u32) -> PyResult<Obj<'p>> {
    for (section, field, scale) in [
        ("verification_budget", "per_call_cost_units", 1),
        (key, "cost_units", multiplier),
    ] {
        if let Some(row) = child(meta, section)? {
            if let Some(value) = row.get_item(field)? {
                if let Some(cost) = parse_cost_units(&value)? {
                    if cost.is_truthy()? {
                        return cost.floor_div(scale)?.mul(2);
                    }
                }
            }
        }
    }
    Ok(zero(meta.py()))
}

#[pyfunction]
fn review_reserve<'p>(meta: &Row<'p>, budget: &Row<'p>) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    let Some(calls) = parse_cost_units(&dict_field!(budget, "model_calls"))? else {
        return Ok(None);
    };
    let Some(limit) = parse_cost_units(
        &budget
            .get_item("max_model_calls")?
            .unwrap_or_else(|| calls.clone()),
    )?
    else {
        return Ok(None);
    };
    let Some(unit) = parse_cost_units(&dict_field!(budget, "per_call_cost_units"))? else {
        return Ok(None);
    };
    let requests = dict_field!(meta, "model_requests");
    let mut used = 0usize;
    if requests.is_truthy()? {
        for row in requests.call_method0("values")?.try_iter()? {
            let r = row?;
            let purpose = if let Ok(data) = r.cast::<PyDict>() {
                dict_field!(data, "purpose")
            } else {
                r.call_method1("get", ("purpose",))?
            };
            used += usize::from(purpose.eq(intern!(meta.py(), "verification"))?);
        }
    }
    let available = remaining(&limit, &used.into_pyobject(meta.py())?.into_any())?;
    let count = if calls.le(&available)? {
        calls
    } else {
        available
    };
    let amount = count.mul(unit)?;
    Ok(Some((count, amount)))
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("AI_COST_BUDGET_KEYS", PyTuple::new(m.py(), LIMITS)?)?;
    m.add_function(wrap_pyfunction!(parse_cost_units, m)?)?;
    m.add_function(wrap_pyfunction!(extract_ai_cost_budget_units, m)?)?;
    m.add_function(wrap_pyfunction!(assess_budget, m)?)?;
    m.add_function(wrap_pyfunction!(commit_budget, m)?)?;
    m.add_function(wrap_pyfunction!(child_cost_units, m)?)?;
    m.add_function(wrap_pyfunction!(refresh_ai_cost, m)?)?;
    m.add_function(wrap_pyfunction!(refresh_llm_totals, m)?)?;
    m.add_function(wrap_pyfunction!(recorded_llm_usage, m)?)?;
    m.add_function(wrap_pyfunction!(settle_child_cost, m)?)?;
    m.add_function(wrap_pyfunction!(parent_headroom, m)?)?;
    m.add_function(wrap_pyfunction!(review_reserve, m)?)
}
