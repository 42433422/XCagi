//! A failed read can be shown to the user, but only a settled failure can
//! precede a later verified result in a goal review.
use super::*;

/// Like Codex remote_file_stream, reject empty non-terminal blocks and gaps.
/// Here offsets count Unicode characters, and retries must agree on the source.
pub fn attachment_segments<R: Report>(
    windows: impl IntoIterator<Item = R>,
    limit: usize,
    chars: impl Fn(&R) -> Result<usize, R::Error>,
) -> Result<Option<Vec<R>>, R::Error> {
    let mut binding: Option<(R, R, R, R)> = None;
    let mut parts = std::collections::BTreeMap::new();
    let mut total = 0;
    for row in windows {
        let (Some(c), Some(text)) = (row.required("coverage")?, row.required("text")?) else {
            return Ok(None);
        };
        let offset = |key| Ok::<_, R::Error>(c.field(key)?.bounded(limit));
        let (Some(start), Some(end), Some(size)) =
            (offset("start")?, offset("end")?, offset("parsed_chars")?)
        else {
            return Ok(None);
        };
        let parser = c.field("parser_status")?;
        let next = c.field("next_offset")?;
        let digest = c.field("parsed_sha256")?;
        if !c.no("parser_partial")?
            || !(parser.is_null() || parser.equals("complete")?)
            || c.text("status", "unknown")?
            || start >= end
            || end > size
            || chars(&text)? != end - start
            || !digest.string().is_some_and(crate::digest_text)
            || (end < size && !next.index(end)?)
            || (end == size && !next.is_null())
        {
            return Ok(None);
        }
        let (Some(name), Some(sha)) = (row.required("name")?, row.required("sha256")?) else {
            return Ok(None);
        };
        let method = c.field("method")?;
        if let Some((file, hash, parsed, parser)) = &binding {
            if size != total
                || !file.same(&name)?
                || !hash.same(&sha)?
                || !parsed.same(&digest)?
                || !parser.same(&method)?
            {
                return Ok(None);
            }
        } else {
            binding = Some((name, sha, digest, method));
            total = size;
        }
        if let Some((prior_end, old)) = parts.insert(start, (end, text.clone())) {
            if prior_end != end || !text.same(&old)? {
                return Ok(None);
            }
        }
    }
    let mut cursor = 0;
    let mut chunks = Vec::with_capacity(parts.len());
    for (start, (end, text)) in parts {
        if start != cursor {
            return Ok(None);
        }
        chunks.push(text);
        cursor = end;
    }
    Ok((chunks.len() >= 2 && cursor == total).then_some(chunks))
}

#[cfg(feature = "python")]
#[pyfunction]
fn attachment_chunks<'py>(windows: &Dict<'py>, limit: usize) -> PyResult<Option<Vec<Value<'py>>>> {
    let rows = windows.iter().map(|(_, source)| source);
    attachment_segments(rows, limit, PyAnyMethods::len)
}

/// Consume each key once, like Codex request_metadata::pending_outputs.
/// A customer ID must resolve to an active record, never an absent name.
pub fn contact_claims<R: Receipt>(
    data: &R,
    missing: &R,
    by_id: bool,
    mut take: impl FnMut(R) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    let (Some(rows), Some(absent)) = (data.list(), missing.list()) else {
        return Ok(false);
    };
    if by_id && absent.len() != 0 {
        return Ok(false);
    }
    let field = if by_id { "id" } else { "customer_name" };
    for row in rows {
        if !row.is_object() || by_id && !row.yes("is_active")? || !take(row.field(field)?)? {
            return Ok(false);
        }
    }
    for name in absent {
        if !take(name)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
fn contact_coverage<'py>(
    keys: &Value<'py>,
    data: &Value<'py>,
    missing: &Value<'py>,
    by_id: bool,
) -> PyResult<bool> {
    let Ok(keys) = keys.cast::<PyList>() else {
        return Ok(false);
    };
    let pending = PySet::empty(keys.py())?;
    let valid =
        |v: &Value<'_>| v.is_exact_instance_of::<PyString>() || v.is_exact_instance_of::<PyInt>();
    for item in keys {
        if !valid(&item) {
            return Ok(false);
        }
        pending.add(item)?;
    }
    Ok(contact_claims(data, missing, by_id, |id| {
        Ok(valid(&id) && pending.discard(id)?)
    })? && pending.is_empty())
}

#[cfg(feature = "python")]
#[pyfunction]
fn customer_read(row: &Value<'_>) -> PyResult<bool> {
    use crate::context::View;
    if row.text("tool_id", "customers")? {
        return row.text("action", "query");
    }
    Ok(row.text("tool_id", "business_db")?
        && row.text("action", "read")?
        && row.field("params")?.text("entity", "customers")?)
}

// A read can contribute only facts from the original authorized call.
// Keep customer IDs until conflicting name/phone pairs have been rejected.
#[cfg(feature = "python")]
#[pyfunction]
fn contact_pairs<'py>(
    order: &Value<'py>,
    rows: &Value<'py>,
    read: &Value<'py>,
    strict: bool,
) -> PyResult<Option<(Bound<'py, PyList>, usize)>> {
    use crate::context::View;
    let py = order.py();
    let contacts = PyDict::new(py);
    let bind = |name: Value<'py>, pair: Value<'py>| {
        if let Some(previous) = contacts.get_item(&name)? {
            return previous.eq(pair);
        }
        contacts.set_item(name, pair)?;
        Ok(true)
    };
    for row in rows.try_iter()? {
        let row = row?;
        let call = read.call1((&row,))?;
        let params = row.field("params")?;
        if call.is_none() || !params.is_object() {
            return Ok(None);
        }
        for key in ["tool_id", "action", "params"] {
            if call.field(key)?.ne(row.field(key)?)? {
                return Ok(None);
            }
        }
        let result = call.field("output")?;
        if !result.yes("success")? {
            return Ok(None);
        }
        if !customer_read(&row)? {
            continue;
        }
        if strict {
            let proof = row.get_item("receipt")?.get_item("verification")?;
            if !proof.text("status", "verified")? || !call.text("status", "completed")? {
                return Ok(None);
            }
        }
        let by_id = !row.text("tool_id", "customers")?;
        if by_id && !result.yes("unique_active_names")? {
            return Ok(None);
        }
        let mut keys = params.field(if by_id { "ids" } else { "customer_names" })?;
        if !by_id && keys.is_none() && result.field("total")?.eq(1)? {
            let mut key = params.field("keyword")?;
            if !key.is_truthy()? {
                key = params.field("unit_name")?;
            }
            keys = PyList::new(py, [key])?.into_any();
        }
        let data = result.field("data")?;
        let absent = result
            .get("missing_names")?
            .unwrap_or_else(|| PyList::empty(py).into_any());
        if !contact_coverage(&keys, &data, &absent, by_id)? {
            return Ok(None);
        }
        let field = if by_id { "unit_name" } else { "customer_name" };
        for item in data.cast::<PyList>()?.iter() {
            let name = item.field(field)?;
            let mut phone = item.field("contact_phone")?;
            if !phone.is_truthy()? {
                phone = intern!(py, "未登记电话").clone().into_any();
            }
            if !name.is_string()
                || !phone.is_string()
                || !phone
                    .call_method0(intern!(py, "isprintable"))?
                    .is_truthy()?
            {
                return Ok(None);
            }
            let pair = (item.field("id")?, phone).into_pyobject(py)?;
            if !bind(name, pair.into_any())? {
                return Ok(None);
            }
        }
        for name in absent.cast::<PyList>()?.iter() {
            if !bind(name, py.None().into_bound(py))? {
                return Ok(None);
            }
        }
    }
    // Like Codex pending_outputs, consume the original key at most once
    // for an exact count. Detail requests may select a subset or repeat names.
    let pairs = PyList::empty(py);
    let mut matched = 0;
    for name in order.try_iter()? {
        let name = name?;
        let Some(pair) = contacts.get_item(&name)? else {
            return Ok(None);
        };
        if strict {
            contacts.del_item(&name)?;
        }
        let phone = if pair.is_none() {
            intern!(py, "未匹配").clone().into_any()
        } else {
            matched += 1;
            pair.get_item(1)?
        };
        pairs.append((name, phone))?;
    }
    Ok((!pairs.is_empty() && (!strict || contacts.is_empty())).then_some((pairs, matched)))
}

fn failure(state: &str) -> bool {
    matches!(
        state,
        "failed"
            | "timed_out"
            | "interrupted"
            | "unknown"
            | "not_started"
            | "not_executed"
            | "cancelled"
            | "rejected"
    )
}

/// Legacy display messages may lack IDs. An explicit mismatch always wins.
pub fn matches<R: Report>(
    row: &R,
    receipt: &R,
    strict: bool,
    consistent: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    let state = row.field("state")?;
    let mode = if strict {
        Binding::Failed
    } else {
        Binding::Display
    };
    Ok(state.string().is_some_and(failure)
        && state.same(&receipt.field("status")?)?
        && bound_ids(row, receipt, mode)?
        && consistent()?)
}

pub fn failed_part<R: Report>(part: &R) -> Result<bool, R::Error> {
    Ok(!part.marked("pending_approval")?
        && !part.marked("committed")?
        && !part.marked("verified")?
        && !part.marked("reconciliation_required")?
        && !part.marked("requires_reconciliation")?
        && !part.yes("success")?
        && !part.yes("ok")?)
}

#[cfg(feature = "python")]
#[pyfunction]
fn matching_read_failure<'py>(
    row: &Dict<'py>,
    receipt: &Dict<'py>,
    steps: &Value<'_>,
    strict: bool,
) -> PyResult<bool> {
    matches(row.as_any(), receipt.as_any(), strict, || {
        consistent(receipt.as_any(), steps)
    })
}
#[cfg(feature = "python")]
fn consistent(receipt: &Value<'_>, steps: &Value<'_>) -> PyResult<bool> {
    for item in envelopes(receipt, steps, true)?.try_iter()? {
        let part = item?.cast_into::<PyDict>()?;
        if !failed_part(part.as_any())? {
            return Ok(false);
        }
        let mut conflict = false;
        crate::outcomes::visit(&part, false, None, |s| conflict |= !failure(s))?;
        if conflict {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Inspect only original failed reads. A later successful write may prove
/// progress during recovery but may never erase an unresolved side effect.
pub fn failed_reads<R: Report, I: IntoIterator<Item = Result<R, R::Error>>>(
    rows: impl Fn() -> Result<I, R::Error>,
    last: impl FnOnce() -> Result<Option<R>, R::Error>,
    recovery: bool,
    mut verify: impl FnMut(&R) -> Result<bool, R::Error>,
    mut consistent: impl FnMut(&R) -> Result<bool, R::Error>,
    mut unknown: impl FnMut(R, bool) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    // Defer expensive verification until a failed attempt and a final
    // completed call could actually prove progress.
    if recovery {
        let Some(last) = last()? else {
            return Ok(false);
        };
        if !last.is_object() || !last.field("state")?.equals("completed")? {
            return Ok(false);
        }
        let mut candidate = false;
        for item in rows()? {
            let row = item?;
            if !row.is_object() {
                return Ok(false);
            }
            if row.field("state")?.equals("failed")? {
                candidate = true;
                break;
            }
        }
        if !candidate {
            return Ok(false);
        }
    }
    let mut failed = false;
    for row in rows()? {
        let row = row?;
        if !row.is_object() {
            return Ok(false);
        }
        let read = row.yes("read_only")?;
        if !read && !recovery {
            return Ok(false);
        }
        if row.text("state", "completed")? && verify(&row)? {
            continue;
        }
        let settled = row.text("state", "failed")?;
        if !read || (recovery && !settled) {
            return Ok(false);
        }
        let Some(receipt) = row.object("receipt")? else {
            return Ok(false);
        };
        if !receipt.no("success")?
            || receipt.marked("needs_user_input")?
            || !matches(&row, &receipt, true, || consistent(&receipt))?
        {
            return Ok(false);
        }
        let report = receipt.field("verification")?;
        if !report.is_null()
            && (!report.is_object()
                || report.marked("accepted")?
                || (row.text("state", "unknown")? && report.no("accepted")?)
                || business_completion(&report)?)
        {
            return Ok(false);
        }
        if unknown(receipt, settled)? {
            return Ok(false);
        }
        failed = true;
    }
    Ok(failed)
}

#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn read_failure_batch(
    rows: &Value<'_>,
    verify: &Value<'_>,
    steps: &Value<'_>,
    recovery: bool,
) -> PyResult<bool> {
    failed_reads(
        || rows.try_iter(),
        || {
            if rows.len()? < 2 {
                Ok(None)
            } else {
                rows.get_item(-1).map(Some)
            }
        },
        recovery,
        |row| verify.call1((row,))?.is_truthy(),
        |receipt| consistent(receipt, steps),
        |receipt, settled| {
            // Ignore only the outer phase. Uncertain nested effects still block publication.
            if settled {
                return unknown_output(&receipt, steps);
            }
            let copy = receipt.cast::<PyDict>()?.copy()?;
            copy.del_item("status")?;
            unknown_output(copy.as_any(), steps)
        },
    )
}

/// A single verified overview can contribute only named public counts.
/// Contradictions suppress one label, without reordering the other facts.
#[cfg(feature = "python")]
fn overview_prefix<'py>(rows: &Value<'py>, verify: &Value<'py>) -> PyResult<String> {
    use crate::context::View;
    let mut facts = indexmap::IndexMap::new();
    let py = rows.py();
    for row in rows.try_iter()? {
        let row = row?;
        let tool = match row.cast::<PyDict>() {
            Ok(d) => dict_field!(d, "tool_id"),
            Err(_) => row.call_method1(intern!(py, "get"), (intern!(py, "tool_id"),))?,
        };
        if !matches!(tool.string(), Some("market" | "delivery"))
            || !row.text("action", "overview")?
            || !row.yes("read_only")?
            || !verify.call1((&row,))?.is_truthy()?
        {
            continue;
        }
        let calls = row.get_item(intern!(py, "receipt"))?.field("tool_calls")?;
        if !calls.is_list() || calls.len()? != 1 {
            continue;
        }
        let call = calls.get_item(0)?;
        let output = call.field("output")?;
        if !call.field("tool_id")?.eq(&tool)?
            || !call.text("action", "overview")?
            || !output.yes("success")?
        {
            continue;
        }
        let data = output.field("data")?;
        let mut count = |label, n: Value<'py>| -> PyResult<()> {
            if n.is_exact_instance_of::<PyInt>() && n.ge(0)? {
                let value = facts.entry(label).or_insert_with(|| Some(n.clone()));
                if value.as_ref().map(|prior| prior.ne(&n)).transpose()? == Some(true) {
                    *value = None;
                }
            }
            Ok(())
        };
        if tool.equals("market")? {
            if data.text("source", "market_admin_catalog")? {
                let counts = data.field("counts")?;
                count("市场商品", counts.field("total")?)?;
                count("在架", counts.field("listed")?)?;
            }
        } else {
            let standard = data.field("standard")?;
            if standard.text("source", "standard_delivery_accounts")? {
                let summary = standard.field("summary")?;
                count("买断交付", summary.field("purchased_accounts")?)?;
                count("完成", summary.field("completed")?)?;
                count("待安装", summary.field("pending_install")?)?;
            }
            count("企业客户", data.field("enterprise_customers")?)?;
        }
    }
    let mut items = Vec::new();
    for (label, value) in facts {
        if let Some(n) = value {
            items.push(format!("{label} {}", n.str()?));
        }
    }
    Ok(if items.is_empty() {
        String::new()
    } else {
        format!("已取得的统计：{}。", items.join("，"))
    })
}

// As in Codex agent/control/completion.rs, a bound terminal reason takes
// priority over free text. A diagnostic is not proof of a settled read.
#[cfg(feature = "python")]
#[pyfunction]
fn read_failure_summary<'py>(
    rows: &Value<'py>,
    verify: &Value<'py>,
    steps: &Value<'py>,
    default: &Value<'py>,
) -> PyResult<Value<'py>> {
    use crate::context::View;
    let py = rows.py();
    let prefix = overview_prefix(rows, verify)?;
    let line = |s: &str| PyString::new(py, &format!("{prefix}{s}")).into_any();
    for dispatch in [true, false] {
        for i in (0..rows.len()?).rev() {
            let row = rows.get_item(i)?;
            let receipt = row.field("receipt")?;
            if !receipt.is_truthy()? {
                continue;
            }
            let valid = || matching_read_failure(row.cast()?, receipt.cast()?, steps, false);
            if dispatch {
                if row.yes("read_only")?
                    && row.text("state", "failed")?
                    && receipt.text("error_code", "worker_execution_failed")?
                    && receipt.text("failure_stage", "dispatch")?
                    && receipt.no("success")?
                    && receipt.field("tool_calls")?.eq(PyList::empty(py))?
                    && row.marked("child_run_id")?
                    && row.marked("child_task_id")?
                    && valid()?
                {
                    let reason = match receipt.field("failure_kind")?.string() {
                        Some("permission") => "查询派发时权限不足，请核对当前账号的查询权限。",
                        Some("transient") => "查询派发时服务暂时不可用，请稍后再查。",
                        Some("permanent") => "查询派发失败，请管理员检查服务配置。",
                        Some("programming") => "查询派发时发生程序错误，请联系管理员。",
                        _ => continue,
                    };
                    return Ok(line(&format!("有一项查询未启动。{reason}")));
                }
            } else {
                let raw = receipt.call_method1(intern!(py, "get"), (intern!(py, "message"),))?;
                if !raw.is_truthy()? {
                    continue;
                }
                let msg = raw.str()?.call_method0(intern!(py, "strip"))?;
                if row.yes("read_only")? && msg.is_truthy()? && msg.ne(default)? && valid()? {
                    let state = row.field("state")?;
                    state.hash_check()?;
                    if matches!(state.string(), Some("cancelled" | "rejected")) {
                        return Ok(line("操作已取消，未执行。"));
                    }
                    return PyString::new(py, &prefix).as_any().add(msg);
                }
            }
        }
    }
    Ok(if prefix.is_empty() {
        default.clone()
    } else {
        line("其余数据未能读取，请重新查询缺失项。")
    })
}

/// Bind public results to the original request in order, like the call and
/// payload in Codex AnyToolResult::into_response. Private keys never become
/// display labels. A malformed final row invalidates the entire projection.
#[cfg(feature = "python")]
#[pyfunction]
fn product_records<'py>(params: &Value<'py>, call: &Value<'py>) -> PyResult<Dict<'py>> {
    use crate::context::{Meter, View};
    use pyo3::types::PyFloat;
    let py = params.py();
    let reject = || Ok(PyDict::new(py));
    if !call.text("tool_id", "products")?
        || !call.text("action", "query")?
        || !call.text("status", "completed")?
    {
        return reject();
    }
    let public = call.field("params")?;
    let result = call.field("output")?;
    let data = result.field("data")?;
    if !params.is_object()
        || params.len()? != 1
        || !public.is_object()
        || public.len()? != 1
        || !result.yes("success")?
        || !data.is_list()
    {
        return reject();
    }
    // A batch has at most 100 keys. One-based missing positions are sorted
    // and unique, so no search or set allocation is needed per displayed row.
    let mut missing = 0_u128;
    let keys = if let Some(keys) = params.get("model_numbers")? {
        let shown = public.field("model_numbers")?;
        let absent = result.field("missing_model_numbers")?;
        let positions = result.field("missing_positions")?;
        let (Some(keys), Some(labels), Some(positions), Some(absent)) =
            (keys.list(), shown.list(), positions.list(), absent.list())
        else {
            return reject();
        };
        if !(1..=100).contains(&keys.len())
            || labels.len() != keys.len()
            || positions.len() != absent.len()
            || data.len()? + positions.len() != keys.len()
        {
            return reject();
        }
        let mut last = 0;
        for (pos, label) in positions.zip(absent) {
            let Some(i) = pos.bounded(keys.len()) else {
                return reject();
            };
            if i <= last || shown.get_item(i - 1)?.ne(label)? {
                return reject();
            }
            last = i;
            missing |= 1 << (i - 1);
        }
        keys.zip(labels).collect()
    } else {
        let key = if params.contains("model_number")? {
            "model_number"
        } else {
            "product_code"
        };
        let (Some(original), Some(label)) = (params.get(key)?, public.get(key)?) else {
            return reject();
        };
        let raw = result.field("raw")?;
        let total = raw.field("total")?;
        let size = data.len()?;
        if size > 1
            || !raw.yes("success")?
            || raw.field("data")?.ne(&data)?
            || total.bounded(1) != Some(size)
        {
            return reject();
        }
        missing = u128::from(size == 0);
        vec![(original, label)]
    };
    let records = PyDict::new(py);
    let mut found = data.try_iter()?;
    for (i, (key, label)) in keys.into_iter().enumerate() {
        if !key.is_string() || (label.ne(&key)? && label.ne("***")?) || records.contains(&key)? {
            return reject();
        }
        if missing & (1 << i) != 0 {
            records.set_item(key, (label, "未找到", "", "", "", false))?;
            continue;
        }
        let Some(item) = found.next().transpose()? else {
            return reject();
        };
        let Ok(item) = item.cast::<PyDict>() else {
            return reject();
        };
        let (Some(model), Some(name), Some(spec), Some(unit), Some(price)) = (
            item.get_item(intern!(py, "model_number"))?,
            item.get_item(intern!(py, "name"))?,
            item.get_item(intern!(py, "specification"))?,
            item.get_item(intern!(py, "unit"))?,
            item.get_item(intern!(py, "price"))?,
        ) else {
            return reject();
        };
        let strip = intern!(py, "strip");
        let lower = intern!(py, "lower");
        if !model.is_string()
            || model
                .call_method0(strip)?
                .call_method0(lower)?
                .ne(label.call_method0(lower)?)?
            || !name.is_exact_instance_of::<PyString>()
            || !name.nonblank()?
        {
            return reject();
        }
        for v in [&spec, &unit, &price] {
            if !(v.is_none()
                || v.is_exact_instance_of::<PyString>()
                || v.integer()
                || v.is_exact_instance_of::<PyFloat>() && v.extract::<f64>()?.is_finite())
            {
                return reject();
            }
        }
        records.set_item(key, (label, name, spec, unit, price, true))?;
    }
    Ok(records)
}

#[cfg(feature = "python")]
native_functions!(pub(super) register;
    contact_coverage, attachment_chunks, matching_read_failure, read_failure_batch, read_failure_summary, product_records,
    customer_read, contact_pairs,
);
