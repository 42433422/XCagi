//! As in Codex agent/control/resume.rs, use the stored owner, and observe an
//! already resident run without replay. Legacy employee IDs never authorize work.
use crate::context::View;
use crate::runtime_receipts::trim;
use crate::{memory_graph::object, runtime_receipts::attr, verification::Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyInt, PyList, PyTuple},
};

const SOURCE: &str = "employee_runtime.task_continuity";
const PROTOCOL: &str = "employee.continuity.plan.v1";
const CONTINUE: &str = "继续执行剩余任务";
type Obj<'a> = Bound<'a, PyAny>;

#[pyfunction]
fn employee_continuity_action<'a>(task: &str, action: &'a str, has_steps: bool) -> Option<&'a str> {
    match trim(action) {
        "" if has_steps => Some("start"),
        "" => (trim(task) == CONTINUE).then_some("resume"),
        op => Some(op),
    }
}

fn text(row: &Obj<'_>, key: &'static str) -> PyResult<String> {
    let v = row.field(key)?;
    if v.truthy()? {
        v.str()?.extract()
    } else {
        Ok(String::new())
    }
}

#[pyfunction]
fn employee_continuity_route(payload: &Obj<'_>) -> PyResult<(String, String)> {
    let id = if payload.field("agent_run_id")?.truthy()? {
        text(payload, "agent_run_id")?
    } else {
        text(payload, "task_id")?
    };
    let canonical = id.starts_with("run_");
    let op = text(payload, "op")?;
    let route = match op.as_str() {
        "read" if !canonical => "history",
        _ if !canonical && !id.is_empty() => "retired",
        // This check follows actor, tool and workspace checks on the host.
        "start"
            if canonical
                || !payload.field("execute_limit")?.is_none()
                || !payload.field("children")?.is_none()
                || !payload.field("chain")?.is_none() =>
        {
            "invalid_start"
        }
        "start" | "read" | "pause" | "resume" | "retry_step" | "cancel" => &op,
        _ => "retired",
    };
    Ok((route.into(), id))
}

#[pyfunction]
fn employee_continuity_resume(status: &str, control: &Obj<'_>) -> PyResult<(bool, bool)> {
    let paused = status == "paused";
    Ok((
        paused,
        paused
            && !control
                .field("resume_status")?
                .string()
                .is_some_and(super::continuity_wait),
    ))
}

// Codex agent/control/spawn.rs bounds a requested profile by parent authority.
// Here every proposed action must be covered before any live permission check.
// Keep duplicate entries and their order. Only the delegated action sees params.
type HandoffScope<'py> = (
    Bound<'py, PyList>,
    Vec<(String, String, bool)>,
    &'static str,
);

#[pyfunction]
fn employee_handoff_scope<'py>(
    permissions: &Bound<'py, PyList>,
    task: &Obj<'py>,
    source: &str,
    tool: &str,
    action: &str,
) -> PyResult<HandoffScope<'py>> {
    let py = task.py();
    let reject = |message| Ok((PyList::empty(py), vec![], message));
    let grant = match task.field("grants")?.cast::<PyDict>() {
        Ok(grants) => grants.get_item(source)?,
        Err(_) => None,
    };
    let Some(grant) = grant.filter(|v| v.is_list()) else {
        return reject("父任务没有可委托的工具范围");
    };
    if !grant.is_truthy()? {
        return reject("父任务没有可委托的工具范围");
    }
    let mut allowed = Vec::with_capacity(permissions.len());
    for raw in permissions.as_any().try_iter()? {
        let raw = raw?;
        allowed.push(if raw.is_truthy()? {
            trim(raw.str()?.extract()?).to_owned()
        } else {
            String::new()
        });
    }
    let grant = grant
        .try_iter()?
        .map(|v| v?.str()?.extract::<String>())
        .collect::<PyResult<_>>()?;
    let scope = PyList::new(py, &allowed)?;
    let Some(actions) = super::employee_handoff_actions(allowed, grant, true) else {
        return reject("父员工不能委托该工具");
    };
    let mut included = false;
    let mut checks = Vec::with_capacity(actions.len());
    for (name, op) in actions {
        let selected = name == tool && op == action;
        included |= selected;
        checks.push((name, op, selected));
    }
    if !included {
        return reject("要执行的工具不在本次委托范围内");
    }
    Ok((scope, checks, ""))
}

#[pyfunction]
fn employee_history_allowed(
    task: &Obj<'_>,
    current: &Obj<'_>,
    employee_id: &str,
) -> PyResult<bool> {
    if !task.is_object()
        || text(task, "user_id")? != text(current, "user_id")?
        || text(task, "tenant_id")? != text(current, "tenant_id")?
    {
        return Ok(false);
    }
    let members = task.field("authorized_employees")?;
    Ok(task.field("owner_employee")?.eq(employee_id)?
        || (members.is_list() && members.contains(employee_id)?))
}

// The parent admission is bound to the invoking actor and Mod. A canonical
// read or mutation additionally requires the original plan and employee grant.
#[pyfunction]
fn employee_continuity_bound<'py>(
    run: &Obj<'py>,
    current: &Obj<'py>,
    proof: Option<(&str, &str, Obj<'py>)>,
) -> PyResult<bool> {
    if run.is_none()
        || !run
            .getattr("user_id")?
            .str()?
            .as_any()
            .eq(current.field("user_id")?.str()?)?
    {
        return Ok(false);
    }
    let record = run.getattr("metadata")?;
    let saved = record.field("runtime_context")?;
    let Some((employee, workspace, digest)) = proof else {
        for key in ["tenant_id", "_actor_authorization", "_mod_authorization"] {
            if !saved.field(key)?.same(&current.field(key)?)? {
                return Ok(false);
            }
        }
        return Ok(true);
    };
    let plan = record.field("plan")?;
    let meta = plan.field("metadata")?;
    Ok(meta
        .field("employee_continuity_protocol")?
        .equals(PROTOCOL)?
        && meta.field("source")?.equals(SOURCE)?
        && record.field("plan_sha256")?.eq(digest.call1((&plan,))?)?
        && meta.field("employee_id")?.eq(employee)?
        && meta.field("workspace_sha256")?.eq(workspace)?
        && super::continuity_scope(&saved, current, &meta)?)
}

// As in the Codex tool registry, the resolved spec supplies identity and risk.
// The trusted host validates the exact arguments before any plan can be admitted.
#[pyfunction]
fn employee_continuity_nodes<'py>(
    steps: &Obj<'py>,
    authorize: &Obj<'py>,
    resolve: &Obj<'py>,
    node: &Obj<'py>,
    failure: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let reject = |code: &str, msg: &str| failure.call1((code, msg));
    let Some(rows) = steps.list().filter(|rows| rows.len() > 0) else {
        return reject("continuity_plan_required", "新任务需要明确的已注册工具步骤");
    };
    let py = steps.py();
    let nodes = PyList::empty(py);
    let mut prior: Option<String> = None;
    for (n, row) in rows.enumerate() {
        if !row.is_object() {
            return reject("continuity_plan_invalid", "任务步骤必须是对象");
        }
        let tool = row.field("tool_id")?;
        let action = row.field("action")?;
        let name = row.field("tool")?;
        let mut pair = tool.string().zip(action.string());
        if !tool.truthy()? {
            if let Some(parts) = name.string().and_then(|s| s.rsplit_once('.')) {
                pair = Some(parts);
            }
        }
        let Some(pair) = pair else {
            return reject(
                "unregistered_continuity_tool",
                "任务仅接受已注册的 tool_id 与 action；工作区脚本不能执行",
            );
        };
        let args = row
            .get("params")?
            .unwrap_or_else(|| PyDict::new(py).into_any());
        let Ok(params) = args.cast::<PyDict>() else {
            return reject("schema_validation_failed", "工具参数必须是对象");
        };
        let denied = authorize.call1((pair.0, pair.1, params))?;
        if denied.is_truthy()? {
            return Ok(denied);
        }
        let spec = resolve.call1(pair)?;
        if spec.is_none() {
            return reject("unregistered_continuity_tool", "工具动作未注册");
        }
        let id = row.get("step_id")?;
        let deps = row.get("depends_on")?;
        if id.as_ref().is_some_and(|v| !v.is_string())
            || deps.as_ref().is_some_and(|v| {
                !v.is_list()
                    || v.list()
                        .is_some_and(|mut it| it.any(|dep| !dep.is_string()))
            })
        {
            return reject("continuity_plan_invalid", "任务节点与依赖格式无效");
        }
        let id = id.map_or_else(|| Ok(format!("s{}", n + 1)), |s| s.extract::<String>())?;
        let deps = deps.map_or_else(
            || Ok(prior.into_iter().collect::<Vec<String>>()),
            |v| v.extract(),
        )?;
        let kwargs = object!(py; node_id:&id, tool_id:spec.getattr("tool_id")?, action:spec.getattr("action")?,
            params:params.copy()?, depends_on:deps, risk:spec.getattr("risk")?, idempotent:spec.getattr("idempotent")?);
        nodes.append(node.call((), Some(&kwargs))?)?;
        prior = Some(id);
    }
    Ok(nodes.into_any())
}

// An imported ledger is evidence only. Unknown top-level fields must survive
// an inspection, and a malformed known section must not become an empty one.
#[pyfunction]
fn employee_ledger_state<'p>(loaded: &Obj<'p>) -> PyResult<Row<'p>> {
    let py = loaded.py();
    let invalid =
        || pyo3::exceptions::PyValueError::new_err("legacy continuity evidence is malformed");
    let source = loaded.cast::<PyDict>().map_err(|_| invalid())?;
    let state = object!(py; tasks:PyDict::new(py), handoffs:PyDict::new(py), tool_calls:PyDict::new(py),
        events:PyList::empty(py), recoveries:PyList::empty(py), restarts:PyList::empty(py),
        side_effects:PyDict::new(py), conversations:PyDict::new(py));
    for (key, value) in state.iter() {
        if let Some(v) = source.get_item(key)? {
            if !v.is_instance(&value.get_type())? {
                return Err(invalid());
            }
        }
    }
    state.update(source.as_mapping())?;
    Ok(state)
}

// Index the actual markers once. Keep ledger order, duplicate markers and the
// host's exact JSON spelling, including matches across nested fields.
#[pyfunction]
fn employee_ledger_pollution<'p>(tasks: &Row<'p>, encode: &Obj<'p>) -> PyResult<Vec<Row<'p>>> {
    let py = tasks.py();
    let mut markers = Vec::new();
    for (_, task) in tasks.iter() {
        let data = task.call_method1(intern!(py, "get"), ("business_data",))?;
        if data.is_truthy()? {
            let marker = data.call_method1(intern!(py, "get"), ("isolation_marker",))?;
            if marker.is_truthy()? {
                markers.push((task, marker.str()?));
            }
        }
    }
    let mut found = Vec::new();
    if markers.is_empty() {
        return Ok(found);
    }
    for (_, task) in tasks.iter() {
        let row = task.cast::<PyDict>()?;
        let blob = encode.call1((
            object!(py,row; business_data,conditions,requirements,steps,context_snapshot),
        ))?;
        let id = dict_field!(row, "task_id");
        for (other, marker) in &markers {
            if marker.is_truthy()? && blob.contains(marker)? && other.field("task_id")?.ne(&id)? {
                for key in ["tenant_id", "user_id", "root_task_id"] {
                    if other.field(key)?.ne(task.field(key)?)? {
                        found.push(object!(py; task_id:task.get_item("task_id")?,
                            foreign_task_id:other.get_item("task_id")?, marker:marker));
                        break;
                    }
                }
            }
        }
    }
    Ok(found)
}

#[pyfunction]
fn employee_ledger_duplicates<'p>(effects: &Row<'p>) -> PyResult<Vec<Obj<'p>>> {
    let integer = effects.py().get_type::<PyInt>();
    let mut duplicates = Vec::new();
    for (key, value) in effects.iter() {
        let n = value.call_method1("get", ("invocations",))?;
        if n.is_truthy()? && integer.call1((n,))?.gt(1)? {
            duplicates.push(key);
        }
    }
    Ok(duplicates)
}

// As in Codex load_suspended_child, read the stored graph. Missing links
// are reported individually and never repaired using caller-supplied IDs.
#[pyfunction]
fn employee_ledger_orphans<'p>(tasks: &Row<'p>) -> PyResult<Vec<Obj<'p>>> {
    let mut missing = Vec::new();
    let empty = PyTuple::empty(tasks.py());
    for (_, task) in tasks.iter() {
        let parent = task.call_method1("get", ("parent_task_id",))?;
        if parent.is_truthy()? && !tasks.contains(parent)? {
            missing.push(task.get_item("task_id")?);
        }
        for id in task
            .call_method1("get", ("child_task_ids", &empty))?
            .try_iter()?
        {
            let id = id?;
            if !tasks.contains(&id)? {
                missing.push(id);
            }
        }
    }
    Ok(missing)
}

#[pyfunction(signature=(code,message,*,task_id=""))]
fn employee_continuity_failure<'p>(
    py: Python<'p>,
    code: &str,
    message: &str,
    task_id: &str,
) -> PyResult<Row<'p>> {
    let evidence = object!(py; E01_task_id:"", E02_parent_task_id:"", E02_child_task_id:"",
        E03_handoff_id:"", E04_source_employee:"", E04_target_employee:"", E05_context_snapshot:PyDict::new(py),
        E06_context_version:0, E07_conversation_id:"", E08_tool_call_id:"", E09_execution_status:"",
        E10_retry_count:0, E11_idempotency_key:"", E12_result_payload:PyDict::new(py), E13_error_code:"",
        E13_error_message:"", E14_recovery_record:PyDict::new(py), E15_event_timestamp:"",
        E16_restart_recovery_record:PyDict::new(py));
    Ok(
        object!(py; success:false, business_success:false, source:SOURCE, task_id:task_id,
        error_code:code, error_message:message, message:message, retryable:false, evidence:evidence),
    )
}

#[pyfunction]
fn employee_continuity_projection<'p>(
    run: &Obj<'p>,
    employee_id: &str,
    planned: &Obj<'p>,
    verified: &Obj<'p>,
    state: &str,
    dimensions: &Obj<'p>,
    clone: &Obj<'p>,
) -> PyResult<Row<'p>> {
    let py = run.py();
    let output = attr!(run, "final_output");
    let business = if output.is_truthy()? {
        output.call_method1("get", ("business_result",))?
    } else {
        py.None().into_bound(py)
    };
    let status = attr!(run, "status");
    let (accepted, completed, independent) =
        super::continuity_receipt(status.extract()?, planned, verified, &business)?;
    let id = attr!(run, "run_id");
    let result = clone.call1((output,))?;
    let steps = PyList::empty(py);
    for step in attr!(run, "steps").try_iter()? {
        let step = step?;
        steps.append(object!(py; step_id:attr!(step,"step_id"), node_id:attr!(step,"node_id"),
            tool_id:attr!(step,"tool_id"), action:attr!(step,"action"), status:attr!(step,"status")))?;
    }
    Ok(
        object!(py; source:SOURCE, employee_id:employee_id, task_id:&id, agent_run_id:&id,
        plan_id:attr!(run,"plan_id"), status:status, state_dimensions:dimensions, execution_state:state,
        pending_approval:state=="waiting_approval", success:accepted, business_success:completed,
        result_payload:result, validation_scope:"canonical_agent_run", independent_verified:independent,
        verification:verified, error_code:attr!(run,"error"), steps:steps),
    )
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    native_functions!(m; employee_continuity_nodes)?;
    m.add("EMPLOYEE_CONTINUITY_SOURCE", SOURCE)?;
    m.add("EMPLOYEE_CONTINUITY_PROTOCOL", PROTOCOL)?;
    m.add("EMPLOYEE_CONTINUE_TEXT", CONTINUE)?;
    native_functions!(m;
        employee_continuity_action, employee_continuity_route, employee_continuity_resume,
        employee_continuity_bound, employee_history_allowed,
        employee_ledger_state, employee_ledger_pollution, employee_ledger_duplicates,
        employee_ledger_orphans, employee_continuity_failure, employee_continuity_projection,
        employee_handoff_scope,
    )
}
