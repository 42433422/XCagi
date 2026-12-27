//! Like Codex tools/sandboxing.rs, select one approval requirement before
//! checking evidence. Only the host may supply session authority and audit data.
#[cfg(feature = "python")]
use pyo3::{
    exceptions::PyKeyError,
    intern,
    prelude::*,
    types::{PyList, PyTuple},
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
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(autonomy_requirement, m)?)?;
    m.add_function(wrap_pyfunction!(employee_risk, m)?)?;
    m.add_function(wrap_pyfunction!(aggregate_risk, m)?)
}
