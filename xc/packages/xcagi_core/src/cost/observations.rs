//! The trace recorder and SQL/memory replay share the same physical call identity.
//! Keep the first observation, including its original creation time, on settlement.
use super::*;
use crate::lifecycle::{model_observation, Observation};
use crate::record::python_request_merge_allowed as can_merge;
use pyo3::sync::PyOnceLock;

fn detached<'p>(item: &Obj<'p>) -> PyResult<Obj<'p>> {
    static COPY: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    COPY.import(item.py(), "copy", "deepcopy")?.call1((item,))
}

fn metadata<'p>(item: &Obj<'p>) -> PyResult<Row<'p>> {
    Ok(item.getattr(intern!(item.py(), "metadata"))?.cast_into()?)
}

#[pyfunction]
pub(super) fn release_gateway_reservation<'p>(run: &Obj<'p>, call: &Row<'p>) -> PyResult<()> {
    release_hold(&metadata(run)?, &call.as_any().get_item("reserved_units")?)
}

/// Codex rollout_budget::record_usage posts measured usage before checking
/// headroom. The gateway CAS supplies the first ledger receipt only; notify
/// the host after commit. Retain XCAGI's unbounded integer wallet units.
#[expect(clippy::too_many_arguments, reason = "Original gateway CAS inputs")]
#[pyfunction]
pub(super) fn post_gateway_usage<'p>(
    run: &Obj<'p>,
    run_id: &Obj<'p>,
    request_id: &Obj<'p>,
    call: &Row<'p>,
    state: &str,
    usage_key: &Obj<'p>,
    settled: &Row<'p>,
    usage: &Row<'p>,
    llm_call: &Obj<'p>,
) -> PyResult<Option<Row<'p>>> {
    use crate::verification::flag;
    let py = run.py();
    macro_rules! record {
        ($($key:literal => $value:expr),+ $(,)?) => {{
            let fields = PyDict::new(py);
            $(fields.set_item(intern!(py, $key), $value)?;)+
            fields
        }};
    }
    let success = state == "completed";
    let status = if success { "completed" } else { "failed" };
    let event = record!("request_id" => request_id, "purpose" => dict_field!(call, "purpose"));
    run.call_method(
        "add_event",
        (format!("runtime.model.{status}"),),
        Some(&record!("data" => event)),
    )?;
    let meta = metadata(run)?;
    if success {
        for field in [
            "runtime_failure_kind",
            "runtime_failure_reason",
            "runtime_failure_stage",
        ] {
            meta.call_method1("pop", (field, py.None()))?;
        }
    }
    release_hold(&meta, &call.as_any().get_item("reserved_units")?)?;
    let verified = flag(call, "model_identity_verified", true)?;
    let provider = call.as_any().get_item("provider_id")?;
    let observed = dict_field!(call, "observed_model");
    let requested = call.as_any().get_item("model")?;
    let model = if observed.is_truthy()? {
        &observed
    } else {
        &requested
    };
    let cost = settled.as_any().get_item("cost_units")?;
    let fields = record!(
        "call_id" => request_id, "provider_id" => &provider, "model" => model,
        "prompt_tokens" => usage.as_any().get_item("prompt_tokens")?,
        "completion_tokens" => usage.as_any().get_item("completion_tokens")?,
        "total_tokens" => usage.as_any().get_item("total_tokens")?,
        "cost_units" => &cost,
        "billing_status" => settled.call_method1("get", ("billing_status", ""))?,
        "status" => status,
        "metadata" => record!(
            "usage_key" => usage_key, "source" => "xiaox.model_gateway",
            "requested_model" => requested, "observed_model" => observed,
            "model_identity_verified" => verified,
            "gateway_attempts_verified" => flag(call, "gateway_attempts_verified", true)?,
        ),
    );
    let calls = run.getattr("llm_calls")?;
    calls.call_method1("append", (llm_call.call((), Some(&fields))?,))?;
    post_charge(&meta, &cost)?;
    if !success
        || !verified
        || call
            .call_method1("get", ("purpose", "execution"))?
            .ne("execution")?
    {
        return Ok(None);
    }
    let observation = dict_field!(call, "observation");
    Ok(Some(record!(
        "request_id" => request_id, "run_id" => run_id,
        "model" => call.as_any().get_item("observed_model")?,
        "provider_id" => provider, "user_id" => run.getattr("user_id")?,
        "latency_ms" => if observation.is_truthy()? { observation.call_method1("get", ("duration_ms",))? } else { py.None().into_bound(py) },
        "token_count" => usage.as_any().get_item("total_tokens")?,
    )))
}

fn recorded<'p>(meta: &Row<'p>) -> PyResult<Option<Row<'p>>> {
    let Some(row) = child(meta, "usage_ledger")? else {
        return Ok(None);
    };
    Ok(dict_field!(&row, "status")
        .eq(intern!(meta.py(), "recorded"))?
        .then_some(row))
}

fn complete(row: &Row<'_>) -> PyResult<bool> {
    Ok(dict_field!(row, "usage_id").is_truthy()? && dict_field!(row, "usage_key").is_truthy()?)
}

#[pyfunction]
pub(super) fn recorded_llm_usage<'p>(call: &Obj<'p>) -> PyResult<Option<Row<'p>>> {
    match recorded(&metadata(call)?)? {
        Some(r) if complete(&r)? => Ok(Some(r)),
        _ => Ok(None),
    }
}

fn ledger_cost<'p>(ledger: &Row<'p>, call: &Obj<'p>) -> PyResult<Obj<'p>> {
    integer(
        &ledger
            .get_item("cost_units")?
            .unwrap_or(call.getattr("cost_units")?),
    )
}

#[pyfunction]
pub(super) fn merge_llm_call<'p>(previous: &Obj<'p>, incoming: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = previous.py();
    macro_rules! keys { ($($f:literal),+) => { [$(intern!(py,$f)),+] }; }
    let identity = || PyValueError::new_err("model receipt identity cannot change");
    let provider = keys!("provider_id", "provider", "model");
    if previous
        .getattr("call_id")?
        .ne(incoming.getattr("call_id")?)?
    {
        return Err(identity());
    }
    for key in provider {
        let (a, b) = (previous.getattr(key)?, incoming.getattr(key)?);
        if a.is_truthy()? && b.is_truthy()? && a.ne(b)? {
            return Err(identity());
        }
    }
    let (old, new) = (metadata(previous)?, metadata(incoming)?);
    for k in keys!(
        "request_id",
        "request_group",
        "attempt",
        "route_identity",
        "usage_key",
        "source"
    ) {
        if let (Some(a), Some(b)) = (old.get_item(k)?, new.get_item(k)?) {
            if a.ne(b)? {
                return Err(identity());
            }
        }
    }
    let (prior, ledger) = (recorded(&old)?, recorded(&new)?);
    if let (Some(a), Some(b)) = (&prior, &ledger) {
        let conflict = || PyValueError::new_err("persisted model usage receipt cannot change");
        for k in keys!("usage_id", "usage_key") {
            if let (Some(id), Some(other)) = (a.get_item(k)?, b.get_item(k)?) {
                if id.is_truthy()? && id.ne(other)? {
                    return Err(conflict());
                }
            }
        }
        if ledger_cost(a, previous)?.ne(ledger_cost(b, incoming)?)? {
            return Err(conflict());
        }
    }
    let status = intern!(py, "status");
    let (a, b) = (previous.getattr(status)?, incoming.getattr(status)?);
    // Legacy receipts may carry null or a future state. Match the host's
    // membership checks, including rejection of unhashable statuses.
    a.hash()?;
    let before = a.extract::<&str>().unwrap_or_default();
    if crate::lifecycle::terminal_model_state(before) || before == "unknown" {
        b.hash()?;
    }
    match model_observation(before, b.extract().unwrap_or_default()) {
        Observation::Keep => Ok(previous.clone()),
        Observation::VerifySettlement => {
            for k in keys!(
                "status",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "cost_units",
                "error"
            ) {
                if previous.getattr(k)?.ne(incoming.getattr(k)?)? {
                    return Err(PyValueError::new_err(
                        "terminal model call receipt cannot change",
                    ));
                }
            }
            if let Some(r) = ledger {
                if complete(&r)? && !prior.as_ref().map(complete).transpose()?.unwrap_or(false) {
                    let saved = detached(previous)?;
                    for k in keys!("billing_status", "billing_source") {
                        saved.setattr(k, incoming.getattr(k)?)?;
                    }
                    let meta = metadata(&saved)?;
                    meta.set_item("usage_ledger", detached(&r)?)?;
                    if let Some(debit) = new.get_item("wallet_debit")? {
                        meta.set_item("wallet_debit", detached(&debit)?)?;
                    }
                    return Ok(saved);
                }
            }
            Ok(previous.clone())
        }
        Observation::Advance => {
            let saved = detached(incoming)?;
            saved.setattr("created_at", previous.getattr("created_at")?)?;
            for k in provider {
                if !saved.getattr(k)?.is_truthy()? {
                    saved.setattr(k, previous.getattr(k)?)?;
                }
            }
            let meta = detached(&old)?.cast_into::<PyDict>()?;
            meta.update(metadata(&saved)?.as_mapping())?;
            saved.setattr("metadata", meta)?;
            Ok(saved)
        }
    }
}

fn higher<'p>(a: Obj<'p>, b: Obj<'p>) -> PyResult<Obj<'p>> {
    Ok(if b.gt(&a)? { b } else { a })
}

fn sum_calls<'p>(calls: &Obj<'p>) -> PyResult<Obj<'p>> {
    let mut total = zero(calls.py());
    for c in calls.try_iter()? {
        total = total.add(integer(&c?.getattr(intern!(calls.py(), "cost_units"))?)?)?;
    }
    Ok(total)
}

// Child costs may have been posted before the corresponding tool projection.
// Compute each snapshot's floor using its last observation per physical call.
#[pyfunction]
pub(super) fn preserve_llm_receipts<'p>(run: &Obj<'p>, previous: Option<&Obj<'p>>) -> PyResult<()> {
    let py = run.py();
    let calls = PyDict::new(py);
    let id = intern!(py, "call_id");
    let field = intern!(py, "llm_calls");
    let meta = metadata(run)?;
    let mut floor = posted(&meta, USED)?;
    let mut extra = None;
    for source in previous.into_iter().chain([run]) {
        let snapshot = metadata(source)?;
        let amount = posted(&snapshot, USED)?;
        let raw = PyDict::new(py);
        for item in source.getattr(field)?.try_iter()? {
            let item = item?;
            let key = item.getattr(id)?;
            raw.set_item(&key, &item)?;
            let saved = match calls.get_item(&key)? {
                Some(old) => merge_llm_call(&old, &item)?,
                None => detached(&item)?,
            };
            calls.set_item(key, saved)?;
        }
        let delta = amount.sub(sum_calls(&raw.values())?)?;
        extra = Some(match extra {
            Some(v) => higher(v, delta)?,
            None => delta,
        });
        floor = higher(floor, amount)?;
    }
    run.setattr(field, calls.values())?;
    if !calls.is_empty() {
        let mut tools = sum_calls(&run.getattr("tool_calls")?)?;
        for source in [run].into_iter().chain(previous) {
            tools = higher(tools, posted(&metadata(source)?, "cost_units_total")?)?;
        }
        meta.set_item("cost_units_total", tools)?;
        refresh_llm_totals(run)?;
        let combined = extra.unwrap().add(posted(&meta, "llm_cost_units_total")?)?;
        meta.set_item(
            USED,
            higher(higher(floor, posted(&meta, USED)?)?, combined)?,
        )?;
        commit_budget(&meta, None)?;
    }
    Ok(())
}

// Keep the model's reservation separate from employee commitments sharing
// the same balance. Python integers retain the exact units of archived rows.
type States<'p> = Bound<'p, pyo3::types::PyFrozenSet>;
fn holds<'p>(calls: &Row<'p>, terminal: &States<'p>) -> PyResult<Obj<'p>> {
    let py = calls.py();
    let mut total = zero(py);
    for (_, call) in calls {
        let row = call.cast::<PyDict>()?;
        let state = dict_field!(row, "state");
        if !terminal.contains(&state)? {
            let units = posted(row, "reserved_units")?;
            if units.gt(0)? {
                total = total.add(units)?;
            }
        }
    }
    Ok(total)
}

/// As in Codex account_thread_goal_usage, only the owning snapshot may
/// settle a reservation. A stale writer can still contribute new request IDs.
#[pyfunction]
pub(super) fn preserve_model_requests<'p>(
    meta: &Row<'p>,
    prior: &Row<'p>,
    cas: bool,
    terminal: &States<'p>,
    digest: &Obj<'p>,
) -> PyResult<()> {
    let Some(old) = child(prior, "xiaox_runtime")? else {
        return Ok(());
    };
    let before = dict_field!(&old, "model_requests");
    if !before.is_truthy()? {
        return Ok(());
    }
    let py = meta.py();
    let runtime = intern!(py, "xiaox_runtime");
    let new = match meta.get_item(runtime)? {
        Some(value) => value,
        None => {
            let copy = detached(&old)?;
            meta.set_item(runtime, &copy)?;
            copy
        }
    };
    let invalid = PyValueError::new_err;
    let new = new
        .cast::<PyDict>()
        .map_err(|_| invalid("model request receipt container cannot change"))?;
    let field = intern!(py, "model_requests");
    let incoming = new
        .get_item(field)?
        .unwrap_or_else(|| PyDict::new(py).into_any());
    let (Ok(before), Ok(incoming)) = (before.cast::<PyDict>(), incoming.cast::<PyDict>()) else {
        return Err(invalid(
            "model request receipts must retain their identities",
        ));
    };
    if before
        .iter()
        .chain(incoming.iter())
        .any(|(_, row)| !row.is_instance_of::<PyDict>())
    {
        return Err(invalid("model request receipts must be objects"));
    }
    let (source, budget, requests) = if cas {
        (new, meta, incoming)
    } else {
        (&old, prior, before)
    };
    let balance = posted(budget, "reserved_cost_units")?.sub(holds(requests, terminal)?)?;
    let other = higher(zero(py), balance)?;
    // Preserve incoming insertion order without deep-copying overlapping
    // receipts twice. Every surviving body must be detached from both writers.
    let merged = incoming.copy()?;
    for (key, value) in incoming {
        if !before.contains(&key)? {
            merged.set_item(key, detached(&value)?)?;
        }
    }
    for (key, original) in before {
        let saved = original.cast::<PyDict>()?;
        let row = detached(&original)?.cast_into::<PyDict>()?;
        if let Some(candidate) = incoming.get_item(&key)? {
            if can_merge(saved, candidate.cast()?, cas, terminal, digest)? {
                row.update(detached(&candidate)?.cast()?)?;
                for (body, hash) in [
                    ("verification_response", "verification_response_digest"),
                    ("inventory_response", "inventory_response_digest"),
                ] {
                    if let (Some(data), Some(expected)) = (row.get_item(body)?, row.get_item(hash)?)
                    {
                        if digest.call1((data,))?.ne(expected)? {
                            return Err(invalid(
                                "model request receipt response does not match its digest",
                            ));
                        }
                    }
                }
            }
        }
        merged.set_item(key, row)?;
    }
    new.set_item(field, &merged)?;
    let flag = intern!(py, "model_reconciliation_required");
    // A corrupt hold must not suppress the original reconciliation marker.
    let mut required = dict_field!(source, "model_reconciliation_required").is_truthy()?;
    if !required {
        for (_, call) in &merged {
            let state = dict_field!(call.cast::<PyDict>()?, "state");
            if !terminal.contains(&state)? && !state.eq(intern!(py, "reserved"))? {
                required = true;
                break;
            }
        }
    }
    if required || old.contains(flag)? || new.contains(flag)? {
        new.set_item(flag, required)?;
    }
    meta.set_item(
        intern!(py, "reserved_cost_units"),
        other.add(holds(&merged, terminal)?)?,
    )
}
