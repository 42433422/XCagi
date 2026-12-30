//! Codex core/src/tools/{approvals,orchestrator}.rs check a request before
//! execution. XCAGI binds it to a delegated event and a durable task receipt.
use crate::task::task_state;
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyFrozenSet, PyList, PySet, PyString, PyTuple},
};

pub mod ledger;
#[cfg(feature = "python")]
pub(crate) mod turn;

type Denial = (&'static str, &'static str);

/// Turn and replay fields have unconditional exclusions. A resumption may
/// additionally fill a missing server value, never replace one already bound.
#[cfg(feature = "python")]
#[pyfunction(signature = (values, blocked, resume=None))]
fn tool_context_fields<'py>(
    values: &Fields<'py>,
    blocked: &Bound<'py, PyFrozenSet>,
    resume: Option<(Fields<'py>, Bound<'py, PyFrozenSet>, Bound<'py, PyTuple>)>,
) -> PyResult<Fields<'py>> {
    let out = match &resume {
        Some((stored, ..)) => stored.clone(),
        None if values.len() > blocked.len() => {
            let out = values.copy()?;
            for key in blocked.iter() {
                if out.contains(&key)? {
                    out.del_item(key)?;
                }
            }
            return Ok(out);
        }
        None => PyDict::new(values.py()),
    };
    for (key, value) in values.iter() {
        if blocked.contains(&key)? {
            continue;
        }
        if let Some((_, server, empty)) = &resume {
            if server.contains(&key)? && !empty.contains(out.get_item(&key)?)? {
                continue;
            }
        }
        out.set_item(key, value)?;
    }
    Ok(out)
}

#[cfg(feature = "python")]
macro_rules! scope_field {
    ($py:expr; $($source:ident => $key:literal),+) => { 'first: {
        $(if let Ok(row) = $source.cast::<PyDict>() {
            let value = dict_field!(row, $key);
            if value.is_truthy()? {
                break 'first value.str()?;
            }
        })+
        intern!($py, "").clone()
    }};
}

// Client intent can span runs. Server intent always retains the original attempt.
// Use Python string operations to preserve historical whitespace and Unicode keys.
#[cfg(feature = "python")]
#[pyfunction]
fn idempotency_scope_keys<'py>(
    context: &Fields<'py>,
    tool_id: &Bound<'py, PyAny>,
    action: &Bound<'py, PyAny>,
    params: &Fields<'py>,
) -> PyResult<(Bound<'py, PyAny>, Bound<'py, PyAny>)> {
    let py = context.py();
    let strip = intern!(py, "strip");
    let client = scope_field!(py; params => "idempotency_key").call_method0(strip)?;
    let host = scope_field!(py; context => "idempotency_key").call_method0(strip)?;
    let tenant = scope_field!(py; context => "tenant_id");
    let task = scope_field!(py; context => "task_id").call_method0(strip)?;
    let run = scope_field!(py; context => "run_id").call_method0(strip)?;
    let empty = intern!(py, "").as_any();
    let address = |scope, key| {
        intern!(py, "{}:{}:{}:{}:{}").call_method1(
            intern!(py, "format"),
            (&tenant, scope, tool_id, action, key),
        )
    };
    let attempt = if task.is_truthy()? { &task } else { &run };
    let server = if host.is_truthy()? {
        address(attempt, &host)?
    } else {
        empty.clone()
    };
    let key = if client.is_truthy()? {
        address(if task.eq(&run)? { empty } else { &task }, &client)?
    } else if server.is_truthy()? {
        server.clone()
    } else {
        address(attempt, empty)?
    };
    Ok((key, server))
}

/// The scope-v2 order is durable. A renewed session must address the original
/// effect while a different principal or Mod must not inherit its receipt.
#[cfg(feature = "python")]
#[pyfunction]
fn replay_scope_fields<'py>(
    ctx: &Fields<'py>,
    params: &Fields<'py>,
    skip: &Bound<'py, PyFrozenSet>,
) -> PyResult<Bound<'py, PyList>> {
    let py = ctx.py();
    let actor = dict_field!(ctx, "_actor_authorization");
    let module = dict_field!(ctx, "_mod_authorization");
    let tenant = scope_field!(py; ctx => "tenant_id");
    let user = scope_field!(py; actor => "user_id", ctx => "actor_id", ctx => "user_id");
    let tenant_mod = scope_field!(py; module => "mod_id", actor => "mod_id", ctx => "mod_id", ctx => "active_mod_id");
    let fields = PyList::new(py, [tenant, user, tenant_mod])?;
    fields.append(tool_context_fields(params, skip, None)?)?;
    Ok(fields)
}

/// Task and tenant mismatches take precedence over both the deadline and
/// the queue state. In particular, never consult a different task's lifecycle.
#[cfg(feature = "python")]
#[pyfunction]
fn approval_subject_denial(
    task: &Bound<'_, PyString>,
    run: &Bound<'_, PyString>,
    linked_task: &Bound<'_, PyString>,
    tenant: &Bound<'_, PyString>,
    owner: &Bound<'_, PyString>,
) -> PyResult<Option<Denial>> {
    Ok(
        if !task.as_any().eq(run)? && !task.as_any().eq(linked_task)? {
            Some((
                "approval_task_mismatch",
                "执行任务与审批任务不一致，已拒绝执行",
            ))
        } else if tenant.is_truthy()? && owner.is_truthy()? && tenant.as_any().ne(owner)? {
            Some(("approval_tenant_mismatch", "其他租户的审批不能授权本任务"))
        } else {
            None
        },
    )
}

/// Check the original task and tenant before consulting its live approval deadline.
#[cfg(feature = "python")]
#[pyfunction]
fn tool_approval_review<'py>(
    task: &Bound<'py, PyString>,
    row: &Bound<'py, PyAny>,
    tenant: &Bound<'py, PyString>,
    expired: &Bound<'py, PyAny>,
    unbound: bool,
) -> PyResult<Option<(Denial, Bound<'py, PyString>)>> {
    let py = row.py();
    let field = |key| -> PyResult<_> {
        if let Some(value) = row.getattr_opt(key)? {
            if value.is_truthy()? {
                return value.str();
            }
        }
        Ok(intern!(py, "").clone())
    };
    let run = field("run_id")?;
    let mismatch =
        approval_subject_denial(task, &run, &field("task_id")?, tenant, &field("tenant_id")?)?;
    if let Some(denial) = mismatch {
        let state = if denial.0 == "approval_task_mismatch" {
            intern!(py, "").clone()
        } else {
            field("state")?
        };
        return Ok(Some((denial, state)));
    }
    let state = field("state")?
        .call_method0("strip")?
        .call_method0("lower")?
        .cast_into::<PyString>()?;
    let stale = expired.call1((run,))?.is_truthy()?
        || field("last_error_code")?.as_any().eq("approval_timeout")?;
    Ok(
        approval_gate(state.to_str().unwrap_or_default(), stale, unbound)
            .map(|(denial, canonical)| (denial, canonical.map_or(state, |s| PyString::new(py, s)))),
    )
}

#[cfg(feature = "python")]
fn scoped(digest: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(digest.is_truthy()? && digest.str()?.to_string_lossy().starts_with("scope-v2:"))
}

/// Unscoped receipts cannot disclose an old result or admit a new effect.
#[cfg(feature = "python")]
#[pyfunction]
fn replay_scope_denial(
    current: &Fields<'_>,
    expected: &Bound<'_, PyAny>,
) -> PyResult<Option<Denial>> {
    let digest = dict_field!(current, "fingerprint");
    Ok(if !scoped(&digest)? {
        Some((
            "idempotency_scope_unverified",
            "原调用缺少身份范围回执，必须核验原结果，不可重复执行",
        ))
    } else if digest.ne(expected)? {
        Some((
            "idempotency_conflict",
            "相同幂等键不能改用新的执行身份或参数",
        ))
    } else {
        None
    })
}

/// Known waits keep their provider state. Only an explicit, settled failure
/// releases the original receipt. Missing or non-boolean success is uncertain.
#[cfg(feature = "python")]
#[pyfunction]
fn retained_tool_result<'py>(
    output: &Fields<'py>,
    unknown: &Fields<'py>,
    facts: Option<(bool, &str, bool)>,
) -> PyResult<Option<Fields<'py>>> {
    let py = output.py();
    if facts.is_some_and(|(pending, wait, _)| pending || !wait.is_empty()) {
        let result = output.copy()?;
        result.set_item(intern!(py, "success"), false)?;
        result.set_item(intern!(py, "retryable"), false)?;
        return Ok(Some(result));
    }
    if matches!(facts, Some((_, _, false))) {
        let raw = dict_field!(output, "execution_status");
        let uncertain = raw.is_truthy()?
            && matches!(
                raw.str()?.call_method0("lower")?.extract::<&str>(),
                Ok("unknown" | "timeout" | "timed_out" | "interrupted")
            );
        if !uncertain {
            let success = dict_field!(output, "success");
            if success.is_exact_instance_of::<pyo3::types::PyBool>() {
                return success.is_truthy()?.then(|| output.copy()).transpose();
            }
        }
    }
    let result = output.copy()?;
    result.update(unknown.as_mapping())?;
    Ok(Some(result))
}

/// A decimal login can name a different account. Use the host's Unicode
/// decimal table and compare every supplied owner before considering roles.
#[cfg(feature = "python")]
#[pyfunction]
fn memory_owner_matches(actor: &Bound<'_, PyAny>, claims: &Bound<'_, PyList>) -> PyResult<bool> {
    let py = actor.py();
    let owner = actor.getattr(intern!(py, "id"))?.str()?;
    let name = actor.getattr(intern!(py, "username"))?.str()?;
    let numeric = name.call_method0(intern!(py, "isdecimal"))?.is_truthy()?;
    for claim in claims.iter() {
        if !claim.eq(&owner)? && (numeric || !claim.eq(&name)?) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Match Codex tools/orchestrator.rs: reject scope violations before any
/// discretionary grant. Live tenant checks and role reads stay host-owned.
#[cfg(feature = "python")]
#[pyfunction]
fn actor_access_denial<'py>(
    ctx: &Fields<'py>,
    actor: &Bound<'py, PyAny>,
    request: (Bound<'py, PyAny>, Bound<'py, PyAny>),
    spec: &Bound<'py, PyAny>,
    params: &Bound<'py, PyAny>,
    entities: &Fields<'py>,
    checks: (Bound<'py, PyAny>, Bound<'py, PyAny>, Bound<'py, PyAny>),
) -> PyResult<Option<(&'static str, Bound<'py, PyString>)>> {
    let py = ctx.py();
    let (tool, action) = request;
    let (business, session, allowed) = checks;
    let deny = |reason, message: &str| Ok(Some((reason, PyString::new(py, message))));
    let get = |key: &str| params.call_method1("get", (key,));
    let database = tool.eq("business_db")?;
    let read = database && action.eq("read")?;
    if read || (database && action.eq("write")?) {
        let tenant = actor.getattr_opt("tenant_id")?;
        if !matches!(tenant, Some(id) if id.is_exact_instance_of::<pyo3::types::PyInt>() && id.gt(0)?)
        {
            return deny("owned_tenant_required", "业务读写需要已认证企业归属");
        }
    }
    let grant = if read {
        reviewed_query_policy("business_db", "read", get("entity")?.eq("products")?).1
    } else {
        None
    };
    let scope = spec
        .getattr("policy")?
        .call_method1("get", ("data_scope",))?;
    let legacy = scope.eq("legacy_global")?;
    for (required, code, reason) in [
        (grant.is_some(), grant, "owned_business_permission_denied"),
        (legacy, None, "legacy_store_not_scoped"),
    ] {
        if required {
            let detail = business.call1((code,))?;
            if !detail.is_none() {
                return Ok(Some((reason, detail.cast_into()?)));
            }
        }
    }
    if tool.eq("memory_v2")? {
        let mut owner = intern!(py, "").clone();
        for (row, key) in [
            (params, "user_id"),
            (params, "userId"),
            (ctx.as_any(), "user_id"),
        ] {
            let value = row.call_method1("get", (key,))?;
            if value.is_truthy()? {
                owner = value.str()?;
                break;
            }
        }
        if !memory_owner_matches(actor, &PyList::new(py, [owner])?)? {
            return deny("memory_owner_mismatch", "只能操作当前账户的记忆");
        }
    }
    if session.call0()?.is_truthy()? {
        return Ok(None);
    }
    let mut permission = spec.getattr("permission")?;
    if read {
        let entity = get("entity")?;
        if entity.is_truthy()? {
            permission = entities.get_item(entity.str()?)?.unwrap_or(permission);
        }
    }
    if permission.is_truthy()? && !allowed.call1((permission,))?.is_truthy()? {
        return deny("permission_denied", "权限不足，已拒绝执行工具");
    }
    Ok(None)
}

/// A local platform overview does not promote the mirrored ERP role.
/// Desktop operations have their own host consent, never a full-chat grant.
#[cfg(feature = "python")]
#[pyfunction]
fn tool_session_granted(
    ctx: &Fields<'_>,
    tool: &Bound<'_, PyAny>,
    actor: &Bound<'_, PyAny>,
    local_overview: bool,
    primary_admin: &Bound<'_, PyAny>,
    desktop_consent: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let py = ctx.py();
    let primary = || primary_admin.call1((ctx,))?.is_truthy();
    if local_overview && primary()? {
        return Ok(true);
    }
    if let Some(role) = actor.getattr_opt(intern!(py, "role"))? {
        if role.eq(intern!(py, "admin"))? {
            return Ok(true);
        }
    }
    if tool.eq(intern!(py, "desktop_automation"))? {
        return desktop_consent.call0()?.is_truthy();
    }
    Ok(dict_field!(ctx, "chat_approval_mode").eq(intern!(py, "full"))? && primary()?)
}

/// Each receipt is classified once by the same retention rules used for replay.
/// A retained non-success is uncertain, whereas a released write is a known failure.
#[cfg(feature = "python")]
#[pyfunction]
fn tool_effect_summary(
    records: &Bound<'_, PyList>,
    retain: &Bound<'_, PyAny>,
) -> PyResult<(&'static str, bool, usize, usize, usize)> {
    let py = records.py();
    let (mut inflight, mut committed, mut unknown, mut failed) = (0, 0, 0, 0);
    for item in records.iter() {
        let row = item.cast::<PyDict>()?;
        let kind = dict_field!(row, "effect_kind");
        let digest = dict_field!(row, "fingerprint");
        let scoped = scoped(&digest)?;
        if scoped && kind.eq(intern!(py, "read"))? {
            continue;
        }
        if dict_field!(row, "inflight").is_truthy()? {
            inflight += 1;
            continue;
        }
        let output = dict_field!(row, "output");
        if !scoped || !kind.eq(intern!(py, "write"))? || !output.is_instance_of::<PyDict>() {
            unknown += 1;
            continue;
        }
        let saved = retain.call1((output,))?;
        if saved.is_none() {
            failed += 1;
        } else if dict_field!(saved.cast::<PyDict>()?, "success")
            .is(pyo3::types::PyBool::new(py, true))
        {
            committed += 1;
        } else {
            unknown += 1;
        }
    }
    let effect = match (inflight + unknown, committed, failed) {
        (0, 0, _) => "none",
        (0, _, 0) => "committed",
        (0, _, _) => "partial",
        _ => "unknown",
    };
    Ok((effect, committed > 0, inflight, unknown, failed))
}

/// Resolve execution aliases before legacy agents. Unrecognized values
/// remain the caller's original observation in the audit record.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn approval_gate(
    state: &str,
    expired: bool,
    unbound: bool,
) -> Option<(Denial, Option<&'static str>)> {
    let state = task_state("execution", state).or_else(|| task_state("agent", state));
    let denial = match state {
        _ if expired => ("approval_expired", "审批已过期，已拒绝执行"),
        Some("rejected") => ("approval_rejected", "任务已驳回，已拒绝执行"),
        Some("cancelled") => ("approval_cancelled", "任务已取消，已拒绝执行"),
        Some("waiting_approval") => ("approval_required", "任务仍在等待审批，已拒绝执行"),
        _ if unbound => (
            "approval_authority_unavailable",
            "原任务的审批队列未绑定，已拒绝写入",
        ),
        _ => return None,
    };
    Some((denial, state))
}

#[cfg(feature = "python")]
#[pyfunction]
fn review_duty_denial(
    context: &Bound<'_, PyDict>,
    tool: &Bound<'_, PyAny>,
    action: &Bound<'_, PyAny>,
    params: &Bound<'_, PyAny>,
) -> PyResult<Option<Denial>> {
    let py = context.py();
    let authorized = |marker: Option<Bound<'_, PyAny>>| -> PyResult<bool> {
        let Some(row) = marker.as_ref().and_then(|m| m.cast::<PyDict>().ok()) else {
            return Ok(false);
        };
        if params.is_none() {
            return Ok(true);
        }
        let key = intern!(py, "source_event_log_id");
        let expected = PyDict::new(py);
        expected.set_item(key, row.get_item(key)?)?;
        params.eq(expected)
    };
    let file = context.get_item(intern!(py, "_file_review_duty"))?;
    let review =
        tool.eq(intern!(py, "dataset_rag"))? && action.eq(intern!(py, "review_local_file"))?;
    if (file.is_some() || review) && (!review || !authorized(file)?) {
        return Ok(Some((
            "file_duty_review_only",
            "文件审核仅限已委任的原观察记录",
        )));
    }
    if let Some(inventory) = context.get_item(intern!(py, "_inventory_review_duty"))? {
        if !tool.eq(intern!(py, "inventory"))?
            || !action.eq(intern!(py, "replenishment_suggest"))?
            || !authorized(Some(inventory))?
        {
            return Ok(Some((
                "inventory_duty_review_only",
                "库存审核委任仅限核对原流水",
            )));
        }
    }
    Ok(None)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_tool_denial(
    raw: &Bound<'_, PyAny>,
    tool: &str,
    action: &str,
) -> PyResult<Option<Denial>> {
    if raw.is_none() {
        return Ok(None);
    }
    if !(raw.is_instance_of::<PyList>()
        || raw.is_instance_of::<PyTuple>()
        || raw.is_instance_of::<PySet>()
        || raw.is_instance_of::<PyFrozenSet>())
    {
        return Ok(Some((
            "employee_allowlist_invalid",
            "员工工具授权无效，已拒绝执行",
        )));
    }
    let scope = format!("{tool}.{action}");
    let mut granted = false;
    let matches = |item: Bound<'_, PyAny>| -> PyResult<bool> {
        let string;
        let name = match item.cast_exact::<PyString>() {
            Ok(name) => name,
            Err(_) => {
                string = item.str()?;
                &string
            }
        };
        Ok(name.to_str().is_ok_and(|s| s == tool || s == scope))
    };
    if let Ok(list) = raw.cast_exact::<PyList>() {
        for item in list.iter() {
            granted |= matches(item)?;
        }
    } else {
        for item in raw.try_iter()? {
            granted |= matches(item?)?;
        }
    }
    Ok((!granted).then_some(("employee_tool_not_granted", "AI 员工未被授权调用该工具")))
}

#[cfg(feature = "python")]
type Review<'py> = (Option<Bound<'py, PyAny>>, Option<Bound<'py, PyAny>>);

/// As in Codex tools/orchestrator.rs, authorize the current request before
/// execution. A returned spec is the only path to a live actor role check.
#[cfg(feature = "python")]
#[pyfunction]
fn tool_request_review<'py>(
    ctx: &Fields<'py>,
    request: (Bound<'py, PyAny>, Bound<'py, PyAny>, Bound<'py, PyAny>),
    managed: &Bound<'py, PyAny>,
    resolved: &Bound<'py, PyAny>,
    lookup: &Bound<'py, PyAny>,
    probe: &Bound<'py, PyAny>,
    deny: &Bound<'py, PyAny>,
) -> PyResult<Review<'py>> {
    let py = ctx.py();
    let (tool, action, params) = request;
    let check = |key: &Bound<'_, PyString>| probe.call1((key,))?.is_truthy();
    let reject = |reason: &str, text: &str| {
        let code = match reason {
            "approval_scope_changed" | "tool_contract_unavailable" => reason,
            "search_identity_required" => "tool_identity_required",
            _ => "tool_permission_denied",
        };
        let normalize = matches!(
            reason,
            "tenant_tool_forbidden" | "tool_contract_unavailable"
        );
        Ok((
            Some(deny.call1((reason, text, code, ctx.py().None(), normalize))?),
            None,
        ))
    };
    if tool.eq(managed)? && !check(intern!(py, "input"))? {
        return reject(
            "mcp_input_scope_denied",
            "MCP 输入未获得当前账号及员工的授权",
        );
    }
    if let Some((reason, text)) = review_duty_denial(ctx, &tool, &action, &params)? {
        return reject(reason, text);
    }
    if tool.eq(intern!(py, "employee"))? && action.eq(intern!(py, "execute"))? {
        let queued = || -> PyResult<bool> {
            if !dict_field!(ctx, "task_id")
                .str()?
                .to_string_lossy()
                .starts_with("employee_event_")
                || !params.is_truthy()?
            {
                return Ok(false);
            }
            let input = params.call_method1("get", ("input",))?;
            Ok(
                matches!(input.cast::<PyDict>(), Ok(data) if dict_field!(data, "trigger_event").is_truthy()?),
            )
        };
        if (ctx.contains(intern!(py, "_employee_event_binding"))? || queued()?)
            && !check(intern!(py, "event"))?
        {
            return reject(
                "employee_event_authority_changed",
                "原事件订阅或企业自治授权已失效",
            );
        }
    }
    if tool.eq(intern!(py, "super_employee"))? {
        let key = if action.eq(intern!(py, "develop"))? {
            "engineering"
        } else {
            "employee"
        };
        let denial = probe.call1((key,))?;
        if !denial.is_none() {
            return Ok((Some(denial), None));
        }
    }
    if ctx.contains(intern!(py, "_credential_authorization"))? && !check(intern!(py, "credential"))?
    {
        return reject(
            "credential_scope_denied",
            "调用凭据已撤销、过期或未授权此能力",
        );
    }
    if let Ok(receipt) = dict_field!(ctx, "_tool_approval_scope").cast::<PyDict>() {
        if dict_field!(receipt, "tool_id").eq(&tool)?
            && dict_field!(receipt, "action").eq(&action)?
            && !execution_scope_matches(receipt, probe.call1(("approval",))?.cast()?)?
        {
            return reject(
                "approval_scope_changed",
                "审批后的身份范围或工具契约已变化，请重新审批",
            );
        }
    }
    if !check(intern!(py, "tenant"))? {
        return reject("tenant_tool_forbidden", "工具不在当前企业可用范围内");
    }
    let spec = if resolved.is_none() {
        lookup.call1((&tool, &action))?
    } else if resolved.getattr(intern!(py, "tool_id"))?.eq(tool.str()?)?
        && resolved.getattr(intern!(py, "action"))?.eq(action.str()?)?
    {
        resolved.clone()
    } else {
        ctx.py().None().into_bound(ctx.py())
    };
    let bound = dict_field!(ctx, "_actor_authorization").is_instance_of::<PyDict>();
    if tool.eq(intern!(py, "internet_search"))? && !bound {
        return reject("search_identity_required", "联网检索需要当前登录身份");
    }
    if (tool.eq(intern!(py, "market"))? || tool.eq(intern!(py, "delivery"))?)
        && !check(intern!(py, "platform"))?
    {
        return reject(
            "platform_read_scope_denied",
            "仅当前已登录的平台管理员可读取平台经营数据",
        );
    }
    if !bound && !ctx.contains(intern!(py, "employee_tool_allowlist"))? {
        return Ok((None, None));
    }
    if spec.is_none() {
        return reject("tool_contract_unavailable", "工具契约不可用，已拒绝执行");
    }
    if let Some((reason, text)) = employee_tool_denial(
        &dict_field!(ctx, "employee_tool_allowlist"),
        spec.getattr(intern!(py, "tool_id"))?.extract()?,
        spec.getattr(intern!(py, "action"))?.extract()?,
    )? {
        return Ok((
            Some(deny.call1((reason, text, "tool_permission_denied", spec))?),
            None,
        ));
    }
    // Catalog receipts decide their own historical scope, including revoked writes.
    Ok((
        None,
        (bound
            && !tool
                .str()?
                .as_any()
                .eq(intern!(py, "catalog_products_v1"))?)
        .then_some(spec),
    ))
}

/// Codex tools/approvals.rs keeps human checkpoints out of automatic review.
/// Only the original wait notice can enter the live actor and policy checks.
#[cfg(feature = "python")]
#[pyfunction]
fn automatic_approval_candidate(
    step: &Bound<'_, PyAny>,
    event: &Bound<'_, PyAny>,
    claims: &Fields<'_>,
) -> PyResult<bool> {
    if step.is_none()
        || step.getattr("tool_id")?.eq("catalog_products_v1")?
        || event.is_none()
        || dict_field!(claims, "waiting_event_id").ne(event.getattr("event_id")?)?
    {
        return Ok(false);
    }
    let data = event.getattr("data")?.cast_into::<PyDict>()?;
    Ok(!dict_field!(&data, "reason").is_truthy()?
        && data.contains("idempotent")?
        && !step
            .getattr("output")?
            .call_method1("get", ("requires_user_decision",))?
            .is_truthy()?)
}

// Signed grants and historical receipts must carry the same optional
// evidence families. Preserve their rejection order across all three gates.
#[cfg(feature = "python")]
const APPROVAL_BINDINGS: [Denial; 3] = [
    ("resume_params_sha256", "审批后的续跑提案已变化"),
    ("enterprise_binding_sha256", "审批后的经营目标绑定已变化"),
    ("development_scope_sha256", "审批后的开发验收范围已变化"),
];

#[cfg(feature = "python")]
type Fields<'py> = Bound<'py, PyDict>;

#[cfg(feature = "python")]
#[pyfunction]
fn approval_scope_change(
    actual: &Fields<'_>,
    expected: &Fields<'_>,
) -> PyResult<Option<&'static str>> {
    for (key, reason) in APPROVAL_BINDINGS {
        if actual.contains(key)? != expected.contains(key)? {
            return Ok(Some(reason));
        }
    }
    Ok(None)
}

#[cfg(feature = "python")]
#[pyfunction]
fn approval_claims_match(
    actual: &Fields<'_>,
    expected: &Fields<'_>,
    signed: bool,
) -> PyResult<bool> {
    if approval_scope_change(actual, expected)?.is_some() {
        return Ok(false);
    }
    let py = actual.py();
    for (key, value) in expected.iter() {
        let observed = actual
            .get_item(key)?
            .unwrap_or_else(|| py.None().into_bound(py));
        let matched = if signed {
            // The existing signed format maps absent and false-like claims to "".
            if observed.is_truthy()? {
                !observed.str()?.as_any().ne(value)?
            } else {
                !intern!(py, "").as_any().ne(value)?
            }
        } else {
            observed.eq(value)?
        };
        if !matched {
            return Ok(false);
        }
    }
    Ok(true)
}

// A live scope check compares only recomputed fields. Unlike a grant it
// does not bind unrelated receipt fields or normalize false-like values.
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn execution_scope_matches(
    actual: &Fields<'_>,
    expected: &Fields<'_>,
) -> PyResult<bool> {
    let get = intern!(actual.py(), "get");
    for (key, value) in expected.iter() {
        if actual.call_method1(get, (key,))?.ne(value)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_scope_matches(
    state: &str,
    context: &Fields<'_>,
    original: &Fields<'_>,
) -> PyResult<bool> {
    if matches!(state, "cancelled" | "failed" | "completed" | "unknown") {
        return Ok(false);
    }
    // A missing original conversation field predates binding that field.
    // Authority fields, however, always compare including a missing value.
    macro_rules! check {
        ($optional:expr, $($key:literal),+) => {$({
            let prior = dict_field!(original, $key);
            if (!$optional || !prior.is_none()) && dict_field!(context, $key).ne(prior)? {
                return Ok(false);
            }
        })+};
    }
    check!(false, "user_id", "local_user_id", "tenant_id");
    check!(false, "mod_id", "active_mod_id");
    check!(false, "_actor_authorization", "_mod_authorization");
    check!(false, "workspace_root", "employee_id");
    check!(false, "employee_tool_allowlist", "_employee_gate_contract");
    check!(true, "session_id", "conversation_id");
    check!(true, "_conversation_revision", "workspace_id");
    Ok(true)
}

// SQL tenancy follows the actual adapter. A bulk product deletion retains
// its original scope even if the registry redirects it to a different tool.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn requires_sql_tenant(adapter: &str, tool: &str, action: &str) -> bool {
    matches!(
        adapter,
        "business_db"
            | "customers"
            | "products"
            | "materials"
            | "sales"
            | "reports"
            | "inventory"
            | "shipment_records"
            | "shipment_orders"
            | "document_template"
            | "purchase"
            | "excel_analysis"
            | "excel_join_compare"
            | "import_excel_to_database"
            | "elt_import"
            | "finance"
            | "employee"
    ) || (tool, action) == ("products", "batch_delete")
}

// The audit label can be narrower than the real role permission.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn receipt_permission(tool: &str, action: &str, permission: &str) -> String {
    match (tool, permission) {
        ("document_template", _) | ("materials", "material.edit") => (),
        ("shipment_records" | "shipment_orders", "shipment.edit") if action != "clear" => (),
        _ => return permission.to_owned(),
    }
    format!("tool.{tool}.{action}")
}

// Contract defaults never authorize a call. Explicit registry permissions
// and live account/Mod checks remain with the dispatching host.
const BARE: [&str; 3] = ["aiopen", "business_db", "employee"];
const READ: [&str; 3] = ["query", "multi_query", "diff_versions"];
const DATASET_READ: &str = "dataset.read";
const DATASET_WRITE: &str = "dataset.write";
const FIXED: [(&str, &str); 8] = [
    ("conversation_history", ""),
    ("image_generate", ""),
    ("enterprise_cognition", ""),
    ("kellai", ""),
    ("tasks", ""),
    ("memory_v2", "memory_v2.write"),
    ("client_product_issue", ""),
    ("elt_import", "elt.execute"),
];
const COSTS: [((&str, &str), u8); 3] = [
    (("aiopen", "chat"), 2),
    (("employee", "execute"), 5),
    (("business_db", "write"), 2),
];
const LOW_COST: u8 = 1;
const COST: u8 = 2;
const SCREEN_LOW: [&str; 3] = ["api_catalog", "ui_sessions", "ui_snapshot"];
const LOW: &str = "low";
const DEFAULT_RISK: &str = "medium";

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn aiopen_tool_risk(action: &str) -> (&'static str, bool) {
    if SCREEN_LOW.contains(&action) {
        (LOW, true)
    } else {
        (DEFAULT_RISK, false)
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_cost_units(tool_id: &str, action: &str, risk: &str) -> u8 {
    COSTS
        .iter()
        .find(|(k, _)| *k == (tool_id, action))
        .map_or(if risk == LOW { LOW_COST } else { COST }, |&(_, v)| v)
}

// Codex core/src/tools/parallel.rs takes the concurrency decision from the
// registry. XCAGI binds that decision to the same action as cost and approval.
#[cfg(any(feature = "python", test))]
fn declared_access(tool: &str, action: &str, risk: &str, read: bool) -> (&'static str, u8, bool) {
    let risk = match risk.trim().to_ascii_lowercase().as_str() {
        "low" => LOW,
        "high" => "high",
        _ => DEFAULT_RISK,
    };
    (
        risk,
        tool_cost_units(tool, action, risk),
        read || (tool == "dataset_rag" && READ.contains(&action)),
    )
}

#[cfg(feature = "python")]
#[pyfunction]
fn tool_action_policy<'py>(
    tool: &str,
    action: &str,
    meta: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = meta.py();
    let granted = pyo3::types::PyBool::new(py, true);
    let risk = dict_field!(meta, "risk");
    let raw = if risk.is_truthy()? {
        risk.str()?
    } else {
        PyString::new(py, DEFAULT_RISK)
    };
    let (risk, cost, read) = declared_access(
        tool,
        action,
        raw.to_str()?,
        dict_field!(meta, "read_only").is(granted),
    );
    let fields = PyDict::new(py);
    fields.set_item("risk", risk)?;
    fields.set_item("cost_units", cost)?;
    let permission = dict_field!(meta, "permission");
    if permission.is_truthy()? {
        fields.set_item("permission", permission.str()?)?;
    } else {
        fields.set_item("permission", tool_permission(tool, action))?;
    }
    fields.set_item("read_only", read)?;
    fields.set_item("idempotent", dict_field!(meta, "idempotent").is(granted))?;
    let keys = dict_field!(meta, "read_only_if_unset");
    let mut valid = PyList::empty(py);
    if let Ok(keys) = keys.cast::<PyList>() {
        for key in keys.iter() {
            if !key.is_instance_of::<PyString>() || !key.is_truthy()? {
                valid = PyList::empty(py);
                break;
            }
            valid.append(key)?;
        }
    }
    fields.set_item("read_only_if_unset", valid)?;
    let policy = PyDict::new(py);
    for key in [
        "approval",
        "compensate",
        "required_any",
        "action_class",
        "requires_write_approval",
        "provider_scope",
        "data_scope",
        "result_semantics",
        "execution_alias",
    ] {
        if let Some(value) = meta.get_item(key)? {
            policy.set_item(key, value)?;
        }
    }
    fields.set_item("policy", policy)?;
    Ok(fields)
}

#[test]
fn access_uses_registry_identity_and_default_risk() {
    assert_eq!(
        declared_access("example", "list", " Low ", false),
        (LOW, LOW_COST, false)
    );
    assert_eq!(
        declared_access("example", "get", "unknown", false),
        (DEFAULT_RISK, COST, false)
    );
    assert!(declared_access("dataset_rag", "multi_query", "high", false).2);
    assert!(!declared_access("mod__dataset_rag", "query", "low", false).2);
}

// A reviewed read is an explicit route. A generic read-only declaration
// cannot select it. Business DB and native actions share the same grants.
fn owned_query(tool: &str, action: &str) -> Option<&'static str> {
    match (tool, action) {
        ("products", "exists" | "query") => Some("product.view"),
        ("customers", "query") => Some("customer.view"),
        ("shipment_records", "query" | "list") => Some("shipment.view"),
        _ => None,
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn reviewed_query_policy(
    tool: &str,
    action: &str,
    products: bool,
) -> (bool, Option<&'static str>, bool) {
    let database = (tool, action) == ("business_db", "read");
    let grant = if database && products {
        owned_query("products", "query")
    } else {
        owned_query(tool, action)
    };
    let registered = matches!(
        (tool, action),
        ("finance", "ledger_query") | ("inventory", "query_transactions")
    );
    (registered || grant.is_some(), grant, database)
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_query_route(
    tool: &str,
    action: &str,
    products: bool,
    client_identity: bool,
    client_ids: bool,
) -> (bool, bool, bool) {
    let (reviewed, grant, database) = reviewed_query_policy(tool, action, products);
    let reject =
        client_identity && (reviewed || tool.starts_with("mod__") || database && client_ids);
    (reviewed, grant.is_some() || database, reject)
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_write_policy(policy: &str, tool: &str, action: &str) -> (bool, bool) {
    let guarded = matches!((tool, action), ("customers" | "products", "batch_delete"));
    (
        matches!(policy, "block" | "model_only") || policy == "allow_once" && !guarded,
        guarded,
    )
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tool_permission(tool_id: &str, action: &str) -> String {
    if let Some(grant) = owned_query(tool_id, action) {
        return grant.to_owned();
    }
    match (tool_id, action) {
        (id, _) if id.starts_with("mod__") => "",
        ("products", _) => "product.edit",
        ("shipment_orders", "generate" | "generate_batch") => "shipment.create",
        ("materials", "list" | "query") => "material.view",
        ("materials", "create" | "update" | "delete" | "batch_delete" | "clear") => "material.edit",
        ("customers", "ensure_exists" | "delete" | "batch_delete" | "clear") => "customer.edit",
        ("shipment_records", "clear") => "shipment.edit",
        ("employee", "context") => "employee.execute",
        (id, _) if BARE.contains(&id) => return format!("{id}.{action}"),
        ("dataset_rag", a) if READ.contains(&a) => DATASET_READ,
        ("dataset_rag", _) => DATASET_WRITE,
        ("template_preview" | "document_template", "list" | "query" | "view" | "get") => "elt.read",
        ("template_preview" | "document_template", _) => "elt.template.manage",
        ("excel_analysis", "read" | "structure" | "query" | "aggregate" | "statistics")
        | ("excel_join_compare", _) => "tool.excel_analysis.read",
        _ => match FIXED.iter().find(|(id, _)| *id == tool_id) {
            Some((_, grant)) => grant,
            None => return format!("tool.{tool_id}.{action}"),
        },
    }
    .to_owned()
}

// Codex codex-api/src/api_bridge.rs separates HTTP errors from
// transport failures. Only explicit backoff signals allow a tool retry.
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn tool_http_error(
    code: &Bound<'_, pyo3::types::PyInt>,
) -> PyResult<Option<(&'static str, bool)>> {
    if code.lt(400)? {
        return Ok(None);
    }
    Ok(http_error(code.extract::<u16>().unwrap_or(u16::MAX)))
}

pub fn http_error(code: u16) -> Option<(&'static str, bool)> {
    Some(match code {
        0..400 => return None,
        400 => ("tool_bad_request", false),
        401 | 403 => ("tool_auth_failure", false),
        404 => ("tool_not_found", false),
        429 => ("tool_rate_limited", true),
        503 => ("tool_unavailable", true),
        500.. => ("tool_upstream_failure", false),
        _ => ("tool_http_failure", false),
    })
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use pyo3::types::{IntoPyDict, PyFrozenSet};
    let py = m.py();
    let entities = ["customers", "products", "materials", "shipment_records"];
    m.add(
        "ENTITY_READ_PERMISSIONS",
        entities
            .map(|id| (id, tool_permission(id, "query")))
            .into_py_dict(py)?,
    )?;
    native_functions!(m;
        automatic_approval_candidate, approval_scope_change, approval_claims_match,
        employee_scope_matches, requires_sql_tenant, receipt_permission, reviewed_query_policy,
        tool_query_route, tool_write_policy,
    )?;
    m.add("AIOPEN_LOW_RISK_ACTIONS", PyFrozenSet::new(py, SCREEN_LOW)?)?;
    m.add("AIOPEN_LOW_RISK", LOW)?;
    m.add("AIOPEN_DEFAULT_RISK", DEFAULT_RISK)?;
    m.add("DATASET_RAG_READ_ACTIONS", PyFrozenSet::new(py, READ)?)?;
    m.add("DATASET_RAG_READ_PERMISSION", DATASET_READ)?;
    m.add("DATASET_RAG_WRITE_PERMISSION", DATASET_WRITE)?;
    m.add("PERMISSION_BARE_PREFIX_TOOLS", PyFrozenSet::new(py, BARE)?)?;
    m.add("PERMISSION_OVERRIDES", FIXED.into_py_dict(py)?)?;
    m.add("TOOL_ACTION_COST_OVERRIDES", COSTS.into_py_dict(py)?)?;
    m.add("DEFAULT_COST", COST)?;
    m.add("DEFAULT_LOW_RISK_COST", LOW_COST)?;
    turn::register(m)?;
    m.add_class::<ledger::ToolLedger>()?;
    native_functions!(m;
        tool_context_fields, replay_scope_fields, idempotency_scope_keys, tool_http_error, tool_permission,
        tool_action_policy, tool_cost_units, aiopen_tool_risk, tool_approval_review,
        replay_scope_denial, retained_tool_result, approval_subject_denial, memory_owner_matches,
        actor_access_denial, tool_session_granted, tool_effect_summary, execution_scope_matches,
        approval_gate, review_duty_denial, employee_tool_denial, tool_request_review,
    )
}

#[test]
fn approval_precedence() {
    assert_eq!(
        approval_gate("waiting_user", false, true).unwrap().1,
        Some("waiting_approval")
    );
    let ((reason, _), _) = approval_gate("rejected", true, true).unwrap();
    assert_eq!(reason, "approval_expired");
    assert_eq!(
        approval_gate("outcome_unknown", false, true).unwrap().1,
        Some("unknown")
    );
    assert_eq!(approval_gate("claimed", false, false), None);
}
