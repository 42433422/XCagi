//! Codex context_manager/normalize indexes both sides by call ID. Here a
//! missing counterpart must stay missing: neither a charge nor a success
//! can be synthesized for a persisted request.
use crate::{
    context::{Meter, View},
    memory_graph::object,
};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyFloat, PyList},
};
use std::collections::HashSet;
type Obj<'p> = Bound<'p, PyAny>;

#[pyfunction]
fn trace_rows<'p>(payload: &Obj<'p>, max_depth: i64) -> PyResult<Vec<Obj<'p>>> {
    let mut seen = HashSet::from([payload.as_ptr()]);
    let mut rows = vec![payload.clone()];
    let mut start = 0;
    for _ in 0..max_depth {
        let end = rows.len();
        if start == end {
            break;
        }
        for i in start..end {
            for key in ["data", "payload", "result"] {
                if let Some(row) = rows[i].get(key)? {
                    if row.is_object() && seen.insert(row.as_ptr()) {
                        rows.push(row);
                    }
                }
            }
        }
        start = end;
    }
    Ok(rows)
}

#[pyfunction]
fn unplanned_trace(rows: &Bound<'_, PyList>, external: bool) -> PyResult<bool> {
    for row in rows.iter() {
        if row.field("action")?.equals("tool_call")? {
            return Ok(true);
        }
        for key in ["toolCall", "tool_call", "tool_call_payload"] {
            if row.field(key)?.is_object() {
                return Ok(true);
            }
        }
        let mut auto = row.field("autoAction")?;
        if !auto.truthy()? {
            auto = row.field("auto_action")?;
        }
        if auto.field("type")?.equals("tool_call")? {
            return Ok(true);
        }
        if !external {
            for key in ["legacy_tool_records", "_tool_records", "tool_records"] {
                let v = row.field(key)?;
                if v.is_list() && v.truthy()? {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

#[pyfunction]
fn project_model_receipts<'p>(
    requests: &Bound<'p, PyDict>,
    calls: &Bound<'p, PyDict>,
    emit: &Obj<'p>,
) -> PyResult<()> {
    // The original Python keys retain their equality, insertion order and
    // Unicode representation. Only positions cross between the two indexes.
    let py = requests.py();
    let positions = PyDict::new(py);
    let mut groups = vec![Vec::new(); requests.len()];
    for (i, (key, _)) in requests.iter().enumerate() {
        positions.set_item(key, i)?;
    }
    let mut calls_by_index = Vec::with_capacity(calls.len());
    for (i, (id, call)) in calls.iter().enumerate() {
        let meta = call.getattr(pyo3::intern!(py, "metadata"))?;
        let mut alias = meta.field("request_id")?;
        if !alias.truthy()? {
            alias = meta.field("raw_trace")?.field("request_id")?;
        }
        let alias = if alias.truthy()? {
            alias.str()?
        } else {
            pyo3::intern!(py, "").clone()
        };
        let mut matches = 0;
        for key in [&id, alias.as_any()] {
            if let Some(j) = positions.get_item(key)? {
                let group = &mut groups[j.extract::<usize>()?];
                if group.last() != Some(&i) {
                    group.push(i);
                    matches += 1;
                }
            }
        }
        calls_by_index.push((id, alias, call, matches, false, false));
    }
    for (key, request) in requests.iter() {
        if !request.is_object() {
            continue;
        }
        let id = key.str()?;
        let indexes = positions
            .get_item(&id)?
            .map(|v| v.extract::<usize>())
            .transpose()?;
        let group = indexes.map_or(&[][..], |j| groups[j].as_slice());
        if let [i] = group {
            let (_, _, call, n, matched, _) = &mut calls_by_index[*i];
            if *n == 1 {
                *matched = true;
                emit.call1((id, request, &*call, false))?;
                continue;
            }
        }
        let conflicts = PyList::empty(py);
        for &i in group {
            let (key, _, _, _, _, conflicted) = &mut calls_by_index[i];
            *conflicted = true;
            conflicts.append(&*key)?;
        }
        emit.call1((id, request, py.None(), conflicts))?;
    }
    for (_, alias, call, _, matched, conflicted) in calls_by_index {
        if !matched {
            emit.call1((alias, py.None(), call, conflicted))?;
        }
    }
    Ok(())
}

// Codex rollout-trace/inference.rs preserves optional terminal usage.
// Presence selects an alias even for null or invalid counts. Only explicit
// legacy metering evidence makes a zero-valued call field meaningful.
fn number(v: Obj<'_>) -> PyResult<Option<Obj<'_>>> {
    if v.is_exact_instance_of::<PyFloat>() {
        let f = v.extract::<f64>()?;
        Ok((f.is_finite() && f >= 0.0).then_some(v))
    } else {
        v.count(0)
    }
}

fn alias<'p>(row: &Obj<'p>, keys: &[&'static str], default: Obj<'p>) -> PyResult<Obj<'p>> {
    for key in keys {
        if let Some(value) = row.get(key)? {
            return Ok(value);
        }
    }
    Ok(default)
}

macro_rules! first {
    ($v:expr) => { $v };
    ($v:expr, $($next:expr),+) => {{
        let v = $v;
        if v.is_truthy()? { v } else { first!($($next),+) }
    }};
}

#[pyfunction]
fn trace_model_receipt<'p>(
    base: &Bound<'p, PyDict>,
    metadata: &Obj<'p>,
    call: &Obj<'p>,
    requested: bool,
    status: &Obj<'p>,
    codecs: (Obj<'p>, Obj<'p>, Obj<'p>),
) -> PyResult<Bound<'p, PyDict>> {
    let py = metadata.py();
    let (error_code, time, digest) = codecs;
    let empty = intern!(py, "").as_any();
    let present = call.is_truthy()?;
    let attr = |name: &str| {
        if present {
            call.getattr(name)
        } else {
            Ok(empty.clone())
        }
    };
    let raw = metadata.field("raw_trace")?;
    let ledger = metadata.field("usage_ledger")?;
    let key = metadata.field("usage_key")?;
    let fields = ["prompt_tokens", "completion_tokens", "total_tokens"];
    let usage = if requested {
        metadata.field("usage")?
    } else if present && !(raw.is_object() && raw.truthy()?) {
        let values = PyDict::new(py);
        let mut metered = key.truthy()? || ledger.truthy()?;
        for name in fields {
            let value = attr(name)?;
            metered = metered || value.truthy()?;
            values.set_item(name, value)?;
        }
        if metered {
            values.into_any()
        } else {
            raw.clone()
        }
    } else {
        let nested = raw.field("usage")?;
        if nested.is_object() && nested.truthy()? {
            nested
        } else {
            raw.clone()
        }
    };
    let tokens = |names: &[&'static str]| alias(&usage, names, metadata.null())?.count(0);
    let input = tokens(&["prompt_tokens", "promptTokens", "input_tokens"])?;
    let output = tokens(&["completion_tokens", "completionTokens", "output_tokens"])?;
    let total = tokens(&["total_tokens", "totalTokens"])?;
    let cost = if requested || !present {
        metadata.field("cost_units")?
    } else {
        let cost = attr("cost_units")?;
        let metered = (ledger.is_object() && ledger.truthy()?)
            || cost.truthy()?
            || input.is_some()
            || output.is_some()
            || total.is_some();
        alias(
            &raw,
            &["cost_units", "costUnits"],
            if metered { cost } else { metadata.null() },
        )?
    };
    let mut latency = first!(attr("latency_ms")?, metadata.null());
    latency = alias(&raw, &["latency_ms", "latencyMs"], latency)?;
    latency = alias(&metadata.field("observation")?, &["duration_ms"], latency)?;
    let diag = metadata.field("diagnostic")?;
    let err = error_code.call1((
        metadata.field("error_code")?,
        diag.field("error_code")?,
        diag.field("failure_kind")?,
        raw.field("error_code")?,
    ))?;
    let target = object!(py;
        provider_id:first!(metadata.field("provider_id")?, attr("provider_id")?).str()?,
        requested_model:first!(metadata.field("requested_model")?, metadata.field("model")?, attr("model")?).str()?,
        observed_model:first!(metadata.field("observed_model")?,raw.field("observed_model")?,empty.clone()).str()?,
        model_identity_verified:metadata.field("model_identity_verified")?.is_true());
    let execution = object!(py; status:status, wait_reason:empty,
        purpose:first!(metadata.field("purpose")?,intern!(py,"execution").as_any().clone()).str()?, error_code:err);
    let usage = object!(py; prompt_tokens:input, completion_tokens:output, total_tokens:total, cost_units:cost.count(0)?,
        billing_status:attr("billing_status")?.str()?, billing_source:attr("billing_source")?.str()?,
        usage_key:first!(key,ledger.field("usage_key")?,empty.clone()).str()?);
    let timing = object!(py; started_at:time.call1((first!(metadata.field("started_at")?,raw.field("started_at")?),))?,
        recorded_at:if present { time.call1((attr("created_at")?,))? } else { metadata.null() },
        finished_at:time.call1((metadata.field("finished_at")?,))?,
        duration_ms:number(alias(metadata, &["duration_ms"], latency)?)?);
    let original = if requested {
        metadata.clone()
    } else if present {
        call.call_method0("to_dict")?
    } else {
        PyDict::new(py).into_any()
    };
    let evidence = object!(py; source:if requested { "agent_runs.metadata.xiaox_runtime.model_requests" } else { "agent_runs.llm_calls" },
        provider_response_id:first!(metadata.field("provider_response_id")?,empty.clone()).str()?,
        receipt_sha256:digest.call1((original,))?);
    let extra = object!(py;
        step_id:first!(metadata.field("step_id")?,raw.field("step_id")?,empty.clone()).str()?,
        logical_call_id:first!(metadata.field("request_group")?,raw.field("request_group")?,dict_field!(base,"call_id")).str()?,
        target:target, execution:execution,
        verification:object!(py; status:"not_applicable", accepted:false, report_sha256:empty),
        reconciliation_required:status.eq("unknown")?, usage:usage, timing:timing, evidence:evidence);
    base.update(extra.as_mapping())?;
    Ok(base.clone())
}

/// Last admitted execution wins ties. Keep arbitrary precision timestamps
/// and never infer the observed identity from the requested model.
#[pyfunction]
fn trace_model_observation<'p>(
    requests: &Bound<'p, PyDict>,
    run_id: &Obj<'p>,
    protocol: &Obj<'p>,
    normalize: &Obj<'p>,
) -> PyResult<(Bound<'p, PyDict>, Obj<'p>)> {
    let py = requests.py();
    let empty = intern!(py, "").as_any();
    let zero = run_id.constant(0);
    let (mut id, mut row, mut latest) = (empty.clone(), PyDict::new(py).into_any(), zero.clone());
    for (key, entry) in requests {
        let purpose = entry.get("purpose")?;
        if !entry.is_object()
            || purpose
                .map(|v| v.ne("execution"))
                .transpose()?
                .unwrap_or(false)
        {
            continue;
        }
        let at = number(entry.field("started_at")?)?.unwrap_or_else(|| zero.clone());
        if at.ge(&latest)? {
            (id, row, latest) = (key, entry, at);
        }
    }
    let usage = row.field("usage")?;
    let verified = row.field("model_identity_verified")?.is_true();
    let provider = first!(row.field("provider_id")?, empty.clone()).str()?;
    let model = if verified {
        first!(row.field("observed_model")?, empty.clone())
    } else {
        empty.clone()
    };
    let trace = object!(py; protocol:protocol, source:"agent_runs.model_observation", display_only:true,
        run_id:run_id, request_id:&id, call_id:id, provider_id:&provider, provider:provider,
        model:model.str()?, requested_model:first!(row.field("model")?,empty.clone()).str()?,
        model_identity_verified:verified, status:normalize.call1((row.field("state")?,))?,
        termination_reason:first!(row.field("termination_reason")?,intern!(py,"unknown").as_any().clone()).str()?,
        attempt:row.field("attempt")?.count(0)?, latency_ms:number(row.field("observation")?.field("duration_ms")?)?,
        prompt_tokens:usage.field("prompt_tokens")?.count(0)?, completion_tokens:usage.field("completion_tokens")?.count(0)?,
        total_tokens:usage.field("total_tokens")?.count(0)?, cost_units:row.field("cost_units")?.count(0)?);
    Ok((trace, row))
}

native_functions!(pub(super) register; trace_rows, unplanned_trace, project_model_receipts, trace_model_receipt, trace_model_observation);
