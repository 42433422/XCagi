//! Codex core/src/tools/{approvals,orchestrator}.rs check a request before
//! execution. XCAGI binds it to a delegated event and a durable task receipt.
use crate::task::task_state;
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyFrozenSet, PyList, PySet, PyString, PyTuple},
};

type Denial = (&'static str, &'static str);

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
    let review = tool.eq("dataset_rag")? && action.eq("review_local_file")?;
    if (file.is_some() || review) && (!review || !authorized(file)?) {
        return Ok(Some((
            "file_duty_review_only",
            "文件审核仅限已委任的原观察记录",
        )));
    }
    if let Some(inventory) = context.get_item(intern!(py, "_inventory_review_duty"))? {
        if !tool.eq("inventory")?
            || !action.eq("replenishment_suggest")?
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
fn tool_http_error(code: &Bound<'_, pyo3::types::PyInt>) -> PyResult<Option<(&'static str, bool)>> {
    if code.lt(400)? {
        return Ok(None);
    }
    Ok(Some(match code.extract::<u16>().unwrap_or(u16::MAX) {
        400 => ("tool_bad_request", false),
        401 | 403 => ("tool_auth_failure", false),
        404 => ("tool_not_found", false),
        429 => ("tool_rate_limited", true),
        503 => ("tool_unavailable", true),
        500.. => ("tool_upstream_failure", false),
        _ => ("tool_http_failure", false),
    }))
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
    m.add_function(wrap_pyfunction!(approval_scope_change, m)?)?;
    m.add_function(wrap_pyfunction!(approval_claims_match, m)?)?;
    m.add_function(wrap_pyfunction!(employee_scope_matches, m)?)?;
    m.add_function(wrap_pyfunction!(requires_sql_tenant, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_permission, m)?)?;
    m.add_function(wrap_pyfunction!(reviewed_query_policy, m)?)?;
    m.add_function(wrap_pyfunction!(tool_write_policy, m)?)?;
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
    m.add_function(wrap_pyfunction!(tool_http_error, m)?)?;
    m.add_function(wrap_pyfunction!(tool_permission, m)?)?;
    m.add_function(wrap_pyfunction!(tool_cost_units, m)?)?;
    m.add_function(wrap_pyfunction!(aiopen_tool_risk, m)?)?;
    m.add_function(wrap_pyfunction!(approval_gate, m)?)?;
    m.add_function(wrap_pyfunction!(review_duty_denial, m)?)?;
    m.add_function(wrap_pyfunction!(employee_tool_denial, m)?)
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
