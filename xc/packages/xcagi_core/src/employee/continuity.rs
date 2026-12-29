//! As in Codex agent/control/resume.rs, use the stored owner, and observe an
//! already resident run without replay. Legacy employee IDs never authorize work.
use crate::context::View;
use crate::runtime_receipts::trim;
use pyo3::prelude::*;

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
    use crate::memory_graph::object;
    use pyo3::{
        intern,
        types::{PyDict, PyList},
    };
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

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    native_functions!(m; employee_continuity_nodes)?;
    m.add("EMPLOYEE_CONTINUITY_SOURCE", SOURCE)?;
    m.add("EMPLOYEE_CONTINUITY_PROTOCOL", PROTOCOL)?;
    m.add("EMPLOYEE_CONTINUE_TEXT", CONTINUE)?;
    native_functions!(m;
        employee_continuity_action, employee_continuity_route, employee_continuity_resume,
        employee_continuity_bound, employee_history_allowed,
    )
}
