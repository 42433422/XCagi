//! Like Codex tools/sandboxing.rs, select one approval requirement before
//! checking evidence. Only the host may supply session authority and audit data.
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyKeyError,
    intern,
    prelude::*,
    types::{PyDict, PyList, PyTuple},
};

const LEVELS: [&str; 4] = ["low", "medium", "high", "blocked"];

pub(crate) fn rank(risk: &str) -> Option<usize> {
    LEVELS.iter().position(|&level| level == risk)
}

#[cfg(feature = "python")]
#[pyfunction]
fn autonomy_requirement(
    levels: (&str, &str),
    veto: bool,
    allow_auto: Option<bool>,
    registry: (bool, bool),
    policies: (&str, &str),
    session: (&str, Bound<'_, PyAny>),
    cooldown: &Bound<'_, PyAny>,
) -> PyResult<(&'static str, &'static str, &'static str)> {
    let (base, explicit) = levels;
    let level = LEVELS[rank(base).unwrap_or(3).max(rank(explicit).unwrap_or(0))];
    let (scope, authorized) = session;
    let (autonomous, release_opt_in) = registry;
    let (medium, high) = policies;
    let auto = allow_auto.unwrap_or(level == "low" || (autonomous && level == "medium"));
    let (decision, reason) = match level {
        _ if veto => ("veto", ""),
        "blocked" => ("blocked", "BLOCKED actions can never execute autonomously"),
        "low" if auto => (
            "allow",
            "LOW risk action is registered for automatic execution",
        ),
        "high" if scope == "desktop_session" && authorized.call0()?.is_truthy()? => (
            "auto_approve",
            "desktop_session: 本机授权与当前全权限自动会话匹配",
        ),
        "medium"
            if matches!(scope, "primary_admin" | "enterprise_owner")
                && authorized.call0()?.is_truthy()? =>
        {
            ("session", "本轮授权优先于默认中风险审批偏好")
        }
        "medium" if auto && medium == "auto_approve" => {
            ("auto_approve", "medium_risk_policy=auto_approve")
        }
        "medium" if auto && medium == "cooldown_60min" => {
            if cooldown.call0()?.is_truthy()? {
                (
                    "cooldown",
                    "medium_risk_policy=cooldown_60min; repeat requires human approval",
                )
            } else {
                (
                    "auto_approve",
                    "medium_risk_policy=cooldown_60min; first action in window",
                )
            }
        }
        "high" if auto && release_opt_in && high == "auto_approve" => {
            ("auto_approve", "high_risk_policy=auto_approve")
        }
        _ => ("require_human", ""),
    };
    Ok((level, decision, reason))
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_risk(
    declared: &str,
    handlers: Vec<String>,
    read_only: bool,
    write_tool: &str,
) -> (&'static str, String) {
    if !write_tool.is_empty() {
        return (
            "high",
            format!("code-write tool {write_tool} forces high risk"),
        );
    }
    let mut inferred = 0;
    let mut burn_in = read_only;
    for item in handlers.iter().map(String::as_str) {
        burn_in &= matches!(item, "agent" | "llm_md" | "echo" | "specialized");
        inferred = inferred.max(match item {
            "shell_exec" | "ssh_exec" | "vibe_edit" | "vibe_heal" | "vibe_code" => 2,
            "agent" | "doc_sync" | "openapi_tool" | "fhd_business" | "http_request" | "webhook" => {
                1
            }
            _ => 0,
        });
    }
    // Only agent can raise the inferred level within the read-only set.
    burn_in &= inferred == 1;
    if burn_in {
        inferred = 0;
    }
    let level = LEVELS[inferred.max(rank(declared).unwrap_or(0))];
    let reason = if burn_in && level == "low" {
        "strict read-only burn-in contract".to_owned()
    } else if level == declared {
        format!("manifest declared risk_level={level}")
    } else {
        format!("handlers inferred risk_level={level}")
    };
    (level, reason)
}

#[cfg(feature = "python")]
type AggregateRisk<'py> = (
    Bound<'py, PyAny>,
    &'static str,
    &'static str,
    Bound<'py, PyList>,
    Bound<'py, PyList>,
);

#[cfg(feature = "python")]
#[pyfunction]
fn aggregate_risk<'py>(
    nodes: &Bound<'py, PyAny>,
    mut level: Bound<'py, PyAny>,
) -> PyResult<AggregateRisk<'py>> {
    let py = nodes.py();
    let blocking = PyList::empty(py);
    let denied = PyList::empty(py);
    let mut highest = None;
    for pair in nodes.try_iter()? {
        let pair = pair?;
        let tuple = if pair.is_instance_of::<PyTuple>() {
            pair
        } else {
            py.get_type::<PyTuple>().call1((pair,))?
        };
        let (id, item) = tuple.extract::<(Bound<'_, PyAny>, Bound<'_, PyAny>)>()?;
        if item
            .getattr(intern!(py, "requires_confirmation"))?
            .is_truthy()?
        {
            blocking.append(id)?;
        } else if !item.getattr(intern!(py, "allowed"))?.is_truthy()? {
            denied.append(id)?;
        }
        let risk = item.getattr(intern!(py, "risk_level"))?;
        let Some(index) = risk.extract::<&str>().ok().and_then(rank) else {
            risk.hash()?;
            return Err(PyKeyError::new_err(risk.unbind()));
        };
        if highest < Some(index) {
            level = risk;
            highest = Some(index);
        }
    }
    let (decision, reason) = if !denied.is_empty() {
        ("blocked", "plan contains actions denied by autonomy_guard")
    } else if !blocking.is_empty() {
        ("require_human", "plan requires human risk approval")
    } else {
        ("allow", "all plan actions approved by autonomy_guard")
    };
    Ok((level, decision, reason, blocking, denied))
}

#[cfg(feature = "python")]
type Obj<'p> = Bound<'p, PyAny>;

#[cfg(feature = "python")]
#[pyfunction]
fn approval_conditions(conditions: &Obj<'_>, node: &Obj<'_>) -> PyResult<bool> {
    if !conditions.is_truthy()? {
        return Ok(false);
    }
    let py = node.py();
    for entry in conditions.call_method0(intern!(py, "items"))?.try_iter()? {
        let (key, expected): (Obj<'_>, Obj<'_>) = entry?.extract()?;
        let actual = node
            .getattr(intern!(py, "params"))?
            .call_method1(intern!(py, "get"), (key,))?;
        if actual.is_none() {
            return Ok(false);
        }
        let reject = if expected.is_instance_of::<PyDict>() {
            let get = intern!(py, "get");
            let op = expected.call_method1(get, ("op", "eq"))?;
            let value = expected.call_method1(get, ("value",))?;
            match op.extract::<&str>().unwrap_or("") {
                "gt" => !actual.gt(value)?,
                "gte" => !actual.ge(value)?,
                "lt" => !actual.lt(value)?,
                "lte" => !actual.le(value)?,
                "neq" => actual.eq(value)?,
                "eq" => actual.ne(value)?,
                "contains" => !actual.str()?.as_any().contains(value.str()?)?,
                _ => false,
            }
        } else {
            actual.ne(expected)?
        };
        if reject {
            return Ok(false);
        }
    }
    Ok(true)
}

// Codex sandboxing::default_exec_approval_requirement distinguishes denial,
// review and skip. XCAGI requires a durable host ID before reporting pending.
#[cfg(feature = "python")]
type Review<'p> = (Bound<'p, PyList>, Bound<'p, PyList>, bool, bool, bool);

#[cfg(feature = "python")]
#[pyfunction]
fn workflow_review<'p>(
    nodes: &Obj<'p>,
    denied: &Obj<'p>,
    blocking: &Obj<'p>,
    force: bool,
    item: &Obj<'p>,
    request: &Obj<'p>,
) -> PyResult<Review<'p>> {
    let py = nodes.py();
    let rows = PyList::empty(py);
    let ids = PyList::empty(py);
    let mut rejected = false;
    for node in nodes.try_iter()? {
        let node = node?;
        let id = node.getattr(intern!(py, "node_id"))?;
        let tool = node.getattr(intern!(py, "tool_id"))?;
        let action = node.getattr(intern!(py, "action"))?;
        let risk = node.getattr(intern!(py, "risk"))?;
        let required = force || blocking.contains(&id)?;
        let empty = intern!(py, "").as_any();
        let (receipt, reason): (Obj<'_>, Obj<'_>) = if denied.contains(&id)? {
            (
                empty.clone(),
                intern!(py, "denied by autonomy_guard").as_any().clone(),
            )
        } else if required {
            request.call1((node,))?.extract()?
        } else {
            (empty.clone(), empty.clone())
        };
        let refused = reason.is_truthy()?;
        let allowed = !refused && !required;
        let failed = refused || required && !receipt.is_truthy()?;
        rejected |= failed;
        let message = if refused {
            &reason
        } else if allowed {
            intern!(py, "deterministic policy allows execution").as_any()
        } else if failed {
            intern!(py, "approval request was not persisted").as_any()
        } else {
            ids.append(&receipt)?;
            intern!(py, "pending human approval").as_any()
        };
        rows.append(item.call1((
            id,
            tool,
            action,
            risk,
            required,
            receipt,
            allowed.then_some(true),
            failed.then_some(true),
            message,
        ))?)?;
    }
    let pending = !ids.is_empty();
    let all = !rows.is_empty() && !rejected && !pending;
    Ok((rows, ids, all, rejected, pending))
}

#[cfg(feature = "python")]
native_functions!(pub(crate) register; autonomy_requirement, employee_risk, aggregate_risk, approval_conditions, workflow_review);
