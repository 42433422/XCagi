//! Employee configuration decisions. The host retains identity, index hashing and I/O.
#[cfg(feature = "python")]
mod continuity;
pub mod dispatch;
#[cfg(feature = "python")]
mod knowledge;
#[cfg(feature = "python")]
mod slots;
pub mod workspace;
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyList, PySet, PyString, PyTuple},
};

// Keep the same identity from discovery to dispatch (Codex tools/registry.rs).
// An alias and an ERP branch cannot both claim the same canonical action.
type Bindings = indexmap::IndexMap<(String, String), usize>;
pub fn action_bindings<R: crate::context::View>(
    registry: &[(String, String)],
    declarations: &[(String, R)],
) -> Result<Bindings, Box<dyn std::error::Error>>
where
    R::Error: std::error::Error + 'static,
{
    use std::collections::{HashMap, HashSet};
    let mut catalog = HashMap::<_, HashSet<_>>::new();
    for (tool, action) in registry {
        catalog
            .entry(tool.as_str())
            .or_default()
            .insert(action.as_str());
    }
    let mut bound = Bindings::new();
    for (index, (name, schema)) in declarations.iter().enumerate() {
        let mut bind = |tool: &str, action: &str| -> Result<(), String> {
            if !catalog.get(tool).is_some_and(|set| set.contains(action))
                || bound.insert((tool.into(), action.into()), index).is_some()
            {
                return Err(format!("员工工具 {name} 的动作映射缺失或不唯一"));
            }
            Ok(())
        };
        let action = schema.field("properties")?.get("action")?;
        let fixed = match name.as_str() {
            "business_db_read" => Some(("business_db", "read")),
            "business_db_write" => Some(("business_db", "write")),
            "excel_schema_understand" => Some(("excel_analysis", "structure")),
            _ => None,
        };
        if let Some((tool, key)) = fixed {
            if action.is_some() {
                return Err(format!("员工工具 {name} 的固定动作不能被参数覆盖").into());
            }
            bind(tool, key)?;
        } else if name == "execute_erp_capability" {
            let choices = schema.field("anyOf")?;
            let branches = choices
                .list()
                .filter(|v| v.len() > 0)
                .ok_or("员工能力投影缺少具体动作")?;
            for branch in branches {
                let fields = branch.field("properties")?;
                if !fields.is_object() {
                    return Err("员工能力投影缺少明确身份".into());
                }
                let unique = |field| -> Result<R, Box<dyn std::error::Error>> {
                    let values = fields.field(field)?.field("enum")?;
                    Ok(values
                        .list()
                        .filter(|v| v.len() == 1)
                        .and_then(|mut v| v.next())
                        .filter(R::is_string)
                        .ok_or("员工能力投影身份必须唯一")?)
                };
                let (tool, key) = (unique("tool_id")?, unique("action")?);
                bind(
                    tool.string().ok_or("员工工具标识无效")?,
                    key.string().ok_or("员工工具动作无效")?,
                )?;
            }
        } else if let Some(spec) = action {
            if !spec.is_object() {
                return Err(format!("员工工具 {name} 的动作契约无效").into());
            }
            let invalid = || format!("员工工具 {name} 必须声明有限且明确的动作");
            let mut declare = |value: R| {
                let key = value
                    .string()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(invalid)?;
                bind(name, key)
            };
            if let Some(value) = spec.get("const")? {
                declare(value)?;
            } else {
                for key in spec
                    .field("enum")?
                    .list()
                    .filter(|v| v.len() > 0)
                    .ok_or_else(invalid)?
                {
                    declare(key)?;
                }
            }
        } else {
            let key = catalog
                .get(name.as_str())
                .filter(|set| set.len() == 1)
                .and_then(|set| set.iter().next())
                .ok_or_else(|| format!("员工工具 {name} 无法映射到唯一的登记动作"))?;
            bind(name, key)?;
        }
    }
    Ok(bound)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_action_bindings(
    registry: Vec<(String, String)>,
    declarations: Vec<(String, Bound<'_, PyAny>)>,
) -> PyResult<Vec<((String, String), usize)>> {
    action_bindings(&registry, &declarations)
        .map(|bindings| bindings.into_iter().collect())
        .map_err(|error| pyo3::exceptions::PyValueError::new_err(error.to_string()))
}

fn grants_action(grant: &indexmap::IndexSet<&str>, token: &str, tool: &str) -> bool {
    grant.contains(token) || grant.contains(tool)
}

// A handoff must cover the entire proposal, unlike discovery which can narrow
// it. Only a historical task grant can contain a wildcard. Keep the exact
// grant spelling, permission order and duplicates for the actor checks.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_handoff_actions(
    scope: Vec<String>,
    grant: Vec<String>,
    legacy: bool,
) -> Option<Vec<(String, String)>> {
    let allowed = grant.iter().map(String::as_str).collect();
    scope
        .iter()
        .map(|token| {
            handoff_action(token, &allowed, legacy)
                .map(|(tool, action)| (tool.into(), action.into()))
        })
        .collect()
}

fn handoff_action<'a>(
    token: &'a str,
    allowed: &indexmap::IndexSet<&str>,
    legacy: bool,
) -> Option<(&'a str, &'a str)> {
    let (tool, action) = token.split_once('.')?;
    (!tool.is_empty()
        && !action.is_empty()
        && !action.contains('.')
        && ((legacy && allowed.contains("*")) || grants_action(allowed, token, tool)))
    .then_some((tool, action))
}

// As in Codex agent/control/spawn.rs, live authority cannot exceed the
// original parent profile. A target-specific task grant is an extra ceiling.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_handoff_grants(
    scope: Vec<String>,
    frozen: &Bound<'_, PyDict>,
    live: &Bound<'_, PyDict>,
    grants: &Bound<'_, PyAny>,
    target: &str,
) -> PyResult<bool> {
    use pyo3::types::PyFrozenSet;
    let covers = |row: &Bound<'_, PyDict>, key: &str, legacy| -> PyResult<bool> {
        let Some(raw) = row.get_item(key)? else {
            return Ok(true);
        };
        if !(raw.is_instance_of::<PyList>()
            || raw.is_instance_of::<PyTuple>()
            || raw.is_instance_of::<PySet>()
            || raw.is_instance_of::<PyFrozenSet>())
        {
            return Ok(false);
        }
        let mut grant = Vec::new();
        for item in raw.try_iter()? {
            let item = item?;
            if !item.is_instance_of::<PyString>() {
                return Ok(false);
            }
            grant.push(item.extract::<String>()?);
        }
        let allowed = grant.iter().map(String::as_str).collect();
        Ok(scope
            .iter()
            .all(|token| handoff_action(token, &allowed, legacy).is_some()))
    };
    for source in [frozen, live] {
        if !covers(source, "employee_tool_allowlist", false)? {
            return Ok(false);
        }
    }
    match grants.cast::<PyDict>() {
        Ok(task) => covers(task, target, true),
        Err(_) => Ok(true),
    }
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_handoff_pending(state: &str) -> bool {
    (crate::task::WAITING.contains(&state) && state != "blocked")
        || matches!(
            state,
            "queued" | "planning" | "running" | "retrying" | "pending" | "accepted" | "processing"
        )
}

// Codex agent/control/spawn.rs intersects inherited authority with the
// worker profile. XCAGI accepts both whole tools and exact tool.action names.
// Preserve manifest order and distinguish absence from an explicit denial.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_tool_intersection(layers: Vec<Vec<String>>) -> Option<Vec<String>> {
    use indexmap::{IndexMap, IndexSet};
    let mut allowed: Option<IndexSet<&str>> = None;
    for layer in &layers {
        let declared: IndexSet<_> = layer
            .iter()
            .map(|s| crate::runtime_receipts::trim(s))
            .filter(|s| !s.is_empty())
            .collect();
        let Some(previous) = allowed else {
            allowed = Some(declared);
            continue;
        };
        let mut by_tool = IndexMap::<_, Vec<_>>::new();
        for &name in &declared {
            by_tool
                .entry(name.split('.').next().unwrap())
                .or_default()
                .push(name);
        }
        let mut next = IndexSet::new();
        for name in previous {
            if let Some((tool, _)) = name.split_once('.') {
                if grants_action(&declared, name, tool) {
                    next.insert(name);
                }
            } else if let Some(names) = by_tool.get(name) {
                next.extend(names.iter().copied());
            }
        }
        allowed = Some(next);
    }
    allowed.map(|names| names.into_iter().map(str::to_owned).collect())
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_explicit_tools<'py>(
    config: &Bound<'py, PyDict>,
    manifest: &Bound<'py, PyDict>,
) -> PyResult<Option<Vec<String>>> {
    use crate::context::View;
    let actions = config.as_any().field("actions")?;
    let agent = actions.field("agent")?;
    let pack = manifest.as_any().field("employee_config_v2")?;
    let mut layers = Vec::new();
    for layer in [config.as_any(), &actions, &agent, &pack, manifest.as_any()] {
        if let Some(items) = layer.get("tools")? {
            let Some(names) = items.list() else {
                return Ok(Some(Vec::new()));
            };
            let tools = names.filter(View::is_string).map(|s| s.extract::<String>());
            layers.push(tools.collect::<PyResult<_>>()?);
        }
    }
    Ok(employee_tool_intersection(layers))
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_read_only(manifest: &Bound<'_, PyDict>, config: &Bound<'_, PyDict>) -> PyResult<bool> {
    use crate::context::View;
    let agent = config.as_any().field("actions")?.field("agent")?;
    let pack = manifest.as_any().field("employee_config_v2")?;
    let read_only = |policy: Bound<'_, PyAny>| policy.field("read_only")?.truthy();
    Ok(read_only(agent.field("workspace")?)?
        || read_only(config.as_any().field("workspace_policy")?)?
        || read_only(pack.field("workspace_policy")?)?)
}

// Existing hints only select from the actor's visible registry, and only
// when no layer declared tools. Interactive chat never consults these hints.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_default_tools(text: &str) -> Vec<&'static str> {
    let matches = |words: &str| words.split_whitespace().any(|word| text.contains(word));
    let mut names = Vec::new();
    if matches("excel 表格 spreadsheet 数据 data sheet csv 汇总 统计 analy 分析 报表 chart 图表 可视 viz plot 看板 dashboard") {
        names.extend(["excel_analysis", "excel_join_compare"]);
    }
    if matches("文档 报告 报表 document word 报价 单据 receipt deliver 交付 generate 合同 contract letter 函 ppt 幻灯 pdf") {
        names.push("generate_office_document");
    }
    if matches("导入 入库 import 批量 bulk 录入 ingest 写库") {
        names.extend(["elt_import", "excel_import"]);
    }
    if names.is_empty() {
        names.extend([
            "excel_analysis",
            "excel_join_compare",
            "generate_office_document",
        ]);
    }
    names
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_conversation(mode: &str, source: &str, surface: &str) -> (bool, bool) {
    use crate::runtime_receipts::trim;
    let mode = trim(mode).to_ascii_lowercase();
    let source = trim(source).to_ascii_lowercase();
    // The delegated IM surface is a literal claim from the trusted dispatcher.
    let client = if source == "xiaox_runtime" {
        surface
    } else {
        &source
    };
    let chat = matches!(mode.as_str(), "interactive_chat" | "chat" | "dialog")
        && matches!(
            client,
            "admin_im" | "mobile_im" | "employee_im" | "admin_console" | "mobile_app"
        );
    let context = matches!(mode.as_str(), "collaboration_context" | "upstream_context")
        || matches!(source.as_str(), "employee_collaboration" | "collaboration");
    (chat, context)
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_flag(value: &str) -> bool {
    matches!(value, "1" | "true" | "yes" | "on")
}

/// Presence of a UI section (including null) and an explicit disabled
/// channel both require translation. An already-executable pack stays intact.
pub fn needs_translation<V: crate::context::View>(v2: &V) -> Result<bool, V::Error> {
    #[derive(serde::Deserialize)]
    enum Marker {
        Present,
        NonNull,
        Truthy,
    }
    // The standalone Mod store renders the same field tests at package time.
    static RULES: std::sync::LazyLock<Vec<(Marker, &str)>> = std::sync::LazyLock::new(|| {
        serde_json::from_str(include_str!("employee/translation.json"))
            .expect("employee field rules")
    });
    for (marker, path) in RULES.iter() {
        let mut fields = path.split('.');
        let name = fields.next_back().expect("field");
        let mut parent = v2.clone();
        for field in fields {
            parent = parent.field(field)?;
        }
        if let Some(value) = parent.get(name)? {
            if match marker {
                Marker::Present => true,
                Marker::NonNull => !value.is_null(),
                Marker::Truthy => value.truthy()?,
            } {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_needs_translation(v2: &Bound<'_, PyAny>) -> PyResult<bool> {
    needs_translation(v2)
}

// Codex agent-roles/src/loader.rs resolves one declaration per name. XCAGI
// also accepts display names, but a collision across distinct IDs never routes.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_pack_match<'py>(
    needle: &Bound<'py, PyString>,
    rows: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let matches = PySet::empty(rows.py())?;
    for row in rows.try_iter()? {
        let row = row?;
        if row.get_item(1)?.eq(needle)? || row.get_item(2)?.eq(needle)? {
            matches.add(row.get_item(0)?)?;
        }
    }
    Ok(if matches.len() == 1 {
        matches.iter().next()
    } else {
        None
    })
}

/// Keep dependency order. Calendar days form a set, with duplicates rejected
/// before the host computes the plan digest or the first zoned slot.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_schedule<'py>(
    schedule: &Bound<'py, PyDict>,
    daily: &Bound<'py, PyTuple>,
) -> PyResult<(Vec<Bound<'py, PyAny>>, Vec<u16>)> {
    use pyo3::exceptions::PyValueError;
    let mut dependencies = Vec::new();
    if let Some(items) = schedule.get_item("depends_on")? {
        let invalid = || PyValueError::new_err("invalid scheduled employee dependencies");
        let seen = PySet::empty(schedule.py())?;
        for item in items.cast::<PyList>().map_err(|_| invalid())? {
            let name = item
                .cast::<PyString>()
                .map_err(|_| invalid())?
                .call_method0("strip")?;
            if !name.is_truthy()? {
                return Err(invalid());
            }
            if !seen.contains(&name)? {
                seen.add(&name)?;
                dependencies.push(name);
            }
        }
    }
    let monthly = schedule.contains("monthdays")?;
    let (key, limit) = if monthly {
        ("monthdays", 31)
    } else {
        ("weekdays", 7)
    };
    let invalid = || PyValueError::new_err(format!("invalid employee schedule {key}"));
    let Some(value) = schedule.get_item(key)? else {
        return Ok((dependencies, daily.extract()?));
    };
    let days = value.cast::<PyList>().map_err(|_| invalid())?;
    if monthly && schedule.contains("weekdays")? || !(1..=limit as usize).contains(&days.len()) {
        return Err(invalid());
    }
    let mut mask = 0u32;
    for day in days {
        if !day.is_exact_instance_of::<PyInt>() {
            return Err(invalid());
        }
        let d = day.extract::<u16>().map_err(|_| invalid())?;
        if !(1..=limit).contains(&d) || mask & (1 << d) != 0 {
            return Err(invalid());
        }
        mask |= 1 << d;
    }
    Ok((
        dependencies,
        (1..=limit).filter(|&d| mask & (1 << d) != 0).collect(),
    ))
}

/// Return short-term enabled, long-term enabled and user-scoped.
#[cfg_attr(feature = "python", pyfunction)]
pub fn memory_options(kind: &str, scope: &str, long_term: bool) -> (bool, bool, bool) {
    let active = !matches!(kind, "none" | "stateless" | "off" | "");
    let shared = matches!(scope, "tenant" | "enterprise" | "tenant_shared");
    (active, active && long_term, !active || !shared)
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn perception_file(suffix: &str) -> &'static str {
    match suffix {
        ".txt" | ".md" | ".markdown" | ".csv" | ".tsv" | ".json" | ".log" | ".yaml" | ".yml"
        | ".py" | ".html" | ".xml" | ".rst" => "document",
        ".png" | ".jpg" | ".jpeg" | ".bmp" | ".gif" | ".tiff" | ".tif" | ".webp" => "image",
        ".wav" | ".mp3" | ".m4a" | ".flac" | ".ogg" | ".aac" => "audio",
        _ => "binary",
    }
}

/// An explicit primary already enabled in the manifest retains its original position.
#[cfg_attr(feature = "python", pyfunction)]
pub fn perception_options(primary: &str, enabled: [bool; 3]) -> (&'static str, Vec<&'static str>) {
    let kinds = ["document", "image", "audio", "text"];
    let mut modes: Vec<_> = kinds
        .into_iter()
        .zip(enabled)
        .filter_map(|(s, on)| on.then_some(s))
        .collect();
    let explicit = kinds.into_iter().find(|&s| s == primary);
    if let Some(s) = explicit.filter(|s| !modes.contains(s)) {
        modes.insert(0, s);
    }
    if !modes.contains(&"text") {
        modes.push("text");
    }
    (explicit.unwrap_or(modes[0]), modes)
}

// Codex state/runtime/reclamation.rs visits due entries in declaration order.
// Wakeup and dispatch take separate snapshots so cancellation during sleep wins.
pub fn employee_cron_window<I, T, E>(
    slots: impl Iterator<Item = Result<(I, T), E>>,
    waiting: bool,
    due: impl Fn(&T) -> Result<bool, E>,
    earlier: impl Fn(&T, &T) -> Result<bool, E>,
) -> Result<(Option<T>, Vec<I>), E> {
    let mut earliest = None;
    let mut ready = Vec::new();
    for slot in slots {
        let (id, time) = slot?;
        if waiting {
            if let Some(first) = &earliest {
                if !earlier(&time, first)? {
                    continue;
                }
            }
            // Once due we cannot shorten the one-second minimum sleep.
            let immediate = due(&time)?;
            earliest = Some(time);
            if immediate {
                break;
            }
        } else if due(&time)? {
            ready.push(id);
        }
    }
    Ok((earliest, ready))
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_cron_deadline<'py>(job: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
    let py = job.py();
    if job.getattr(intern!(py, "pending_execution"))?.is_truthy()? {
        return Ok(None);
    }
    let retry = job.getattr(intern!(py, "next_retry_at"))?;
    let slot = if retry.is_none() {
        job.getattr(intern!(py, "next_run_at"))?
    } else {
        retry
    };
    Ok((!slot.is_none()).then_some(slot))
}

#[cfg(feature = "python")]
#[pyfunction(name = "employee_cron_window")]
fn py_cron_window<'py>(
    jobs: &Bound<'py, PyAny>,
    utc: &Bound<'py, PyAny>,
    zoneinfo: &Bound<'py, PyAny>,
    now: &Bound<'py, PyAny>,
    waiting: bool,
) -> PyResult<(f64, Vec<Bound<'py, PyAny>>)> {
    let py = jobs.py();
    let deadline = |job: &Bound<'py, PyAny>| -> PyResult<Option<Bound<'py, PyAny>>> {
        let Some(time) = employee_cron_deadline(job)? else {
            return Ok(None);
        };
        // Equal local clocks may denote different instants during a DST fold.
        // Keep one immutable ZoneInfo conversion per job, keyed by slot identity.
        let key = intern!(py, "_utc_slot");
        if let Some(cache) = job.getattr_opt(key)?.filter(|c| !c.is_none()) {
            let pair = cache.cast::<PyTuple>()?;
            if pair.get_item(0)?.is(&time) {
                return pair.get_item(1).map(Some);
            }
        }
        let tz = time.getattr(intern!(py, "tzinfo"))?;
        if tz.is(utc) {
            return Ok(Some(time));
        }
        let normalized = time.call_method1(intern!(py, "astimezone"), (utc,))?;
        if tz.get_type().is(zoneinfo) {
            job.setattr(key, (time, &normalized))?;
        }
        Ok(Some(normalized))
    };
    let slots = jobs.try_iter()?.filter_map(|item| {
        item.and_then(|job| Ok(deadline(&job)?.map(|time| (job, time))))
            .transpose()
    });
    let (first, mut due) =
        employee_cron_window(slots, waiting, |t| t.le(now), |t, first| t.lt(first))?;
    let delay = match first {
        Some(time) => time
            .sub(now)?
            .call_method0(intern!(py, "total_seconds"))?
            .extract::<f64>()?
            .clamp(1.0, 60.0),
        None => 60.0,
    };
    for job in &mut due {
        *job = job.getattr(intern!(py, "job_id"))?;
    }
    Ok((delay, due))
}

/// Dependencies require success. A successor can also follow a settled
/// failure, but never a missing finish, a live lease or another owner's row.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_cron_settled(
    queued: [String; 4],
    original: [String; 4],
    state: &str,
    finished: bool,
    leased: bool,
    dependency: bool,
) -> bool {
    queued == original
        && finished
        && !leased
        && (matches!(state, "completed" | "succeeded")
            || (!dependency && crate::task::TERMINAL.contains(&state)))
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_cron_state(
    enabled: bool,
    running: bool,
    pending: bool,
    status: &str,
    retry: bool,
    scheduled: bool,
) -> &str {
    match () {
        _ if !enabled => "disabled",
        _ if running => "running",
        _ if pending || status == "blocked_config" => status,
        _ if retry => "retrying",
        _ if scheduled => "scheduled",
        _ => "stopped",
    }
}

/// Return (record, notify). A verified original occurrence closes an open
/// incident even if this tick failed. Missing evidence never closes it.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_cron_incident(
    open: bool,
    failed: bool,
    verified: bool,
    since_notice_secs: Option<f64>,
) -> (bool, bool) {
    if verified {
        return (open, false);
    }
    let due = !open || since_notice_secs.is_none_or(|age| age >= 300.0);
    (failed, failed && due)
}

// A confirmed SQL admission releases the slot even on business failure.
// No admission retries after cancellation or a change in schedule ownership.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_cron_admission(
    active: bool,
    discovery_failed: bool,
    unaccounted: usize,
    receipts: bool,
    retries: u64,
) -> (bool, bool, u64, u64) {
    if !active {
        return (false, false, retries, 0);
    }
    if discovery_failed || unaccounted != 0 {
        let shift = retries.min(5);
        let delay = crate::task::backoff(shift as i32, 15., 2., 300.);
        return (false, false, shift + 1, delay as u64);
    }
    (true, receipts, 0, 0)
}

/// Every registered scope needs a durable current-slot receipt. A failed
/// business result accounts for admission but cannot make the tick successful.
#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_cron_tick(
    active: bool,
    discovery_failed: bool,
    counts: (usize, usize, usize),
    retries: u64,
) -> (bool, bool, bool, usize, u64, u64) {
    let (registered, covered, successful) = counts;
    let missing = registered.abs_diff(covered);
    let (complete, admitted, retries, delay) =
        employee_cron_admission(active, discovery_failed, missing, covered != 0, retries);
    (
        complete,
        admitted,
        admitted && successful == covered,
        missing,
        retries,
        delay,
    )
}

const MEMORY_PREFIX: &str = "emp:v2:";

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_memory_owner(owner: &str) -> bool {
    owner
        .strip_prefix(MEMORY_PREFIX)
        .is_some_and(crate::digest_text)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_run_source(metadata: &Bound<'_, PyDict>) -> PyResult<bool> {
    for key in ["run_id", "agent_run_id", "employee_run_id"] {
        let Some(value) = metadata.get_item(key)? else {
            continue;
        };
        if value.is_instance_of::<PyString>()
            || value.is_instance_of::<PyInt>() && !value.is_instance_of::<PyBool>()
        {
            let text = value.str()?.call_method0(intern!(metadata.py(), "strip"))?;
            if text.is_truthy()? && !text.eq("0")? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

#[cfg(feature = "python")]
fn employee_execution(meta: &Bound<'_, PyDict>, long_term: bool) -> PyResult<bool> {
    let status = dict_field!(meta, "execution_status");
    Ok(status.is_instance_of::<PyString>()
        && (status.eq("completed")? || status.eq("failed")?)
        && (!long_term
            || (dict_field!(meta, "provenance_status").eq("linked_run")?
                && employee_run_source(meta)?)))
}

/// Projection and recall share one execution and provenance check. The host
/// recomputes the owner with MemoryScope before accepting a private/shared row.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_observation_scope(meta: &Bound<'_, PyDict>) -> PyResult<Option<bool>> {
    if !dict_field!(meta, "scope_version").eq(2)? {
        return Ok(None);
    }
    let scope = dict_field!(meta, "memory_scope");
    // Preserve the authority's set-membership errors for malformed containers.
    scope.hash()?;
    let private = scope.eq("user")?;
    if !private && !scope.eq("tenant")? {
        return Ok(None);
    }
    dict_field!(meta, "execution_status").hash()?;
    Ok(
        (dict_field!(meta, "verified_business_result").is(PyBool::new(meta.py(), false))
            && employee_execution(meta, true)?)
        .then_some(private),
    )
}

/// As in Codex state::runtime::memories, check source eligibility before
/// retention. XCAGI additionally binds the first valid execution to its owner.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_observation<'py>(
    owner: &Bound<'py, PyAny>,
    row: &Bound<'py, PyAny>,
    retained: &Bound<'py, PyAny>,
    expired: bool,
    owns: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    use crate::context::{Meter, View};
    // The namespace parser only accepts ASCII hex. Unpaired surrogates and
    // non-string owners cannot establish authority even on the shared path.
    if !owner.string().is_some_and(employee_memory_owner) {
        return Ok(None);
    }
    let py = owner.py();
    let row = row.cast::<PyDict>()?;
    if dict_field!(row, "source").ne(intern!(py, "agent_observation"))?
        || dict_field!(row, "memory_type").ne(intern!(py, "episodic"))?
    {
        return Ok(None);
    }
    let status = dict_field!(row, "status");
    status.hash()?;
    let timestamp = dict_field!(row, "recorded_at_utc");
    if !(status.eq(intern!(py, "pending"))? || status.eq(intern!(py, "active"))?)
        || dict_field!(row, "source_policy").eq(intern!(py, "blocked"))?
        || !dict_field!(row, "value").field("statement")?.nonblank()?
        || !timestamp.is_string()
    {
        return Ok(None);
    }
    let marker = retained.call1((timestamp, expired))?;
    if marker.is_none() {
        return Ok(None);
    }
    for entry in dict_field!(row, "evidence").list().into_iter().flatten() {
        if entry
            .field("kind")?
            .ne(intern!(py, "employee_execution_summary"))?
            || !marker.call1((&entry,))?.is_truthy()?
        {
            continue;
        }
        let meta = entry.cast::<PyDict>()?;
        if let Some(private) = employee_observation_scope(meta)? {
            if owns.call1((owner, meta, private))?.is_truthy()? {
                let data = meta.copy()?;
                data.del_item("kind")?;
                return Ok(Some(data));
            }
        }
    }
    Ok(None)
}

/// Codex memory citations retain the originating thread. Employee observations
/// additionally require a tenant and worker match, even when shared.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_memory_matches(
    meta: &Bound<'_, PyDict>,
    employee: &Bound<'_, PyString>,
    tenant: &Bound<'_, PyString>,
    viewer: &Bound<'_, PyString>,
    private: bool,
    long_term: bool,
) -> PyResult<bool> {
    let identity = |key: &str, expected: &Bound<'_, PyString>| -> PyResult<bool> {
        let Some(value) = meta.get_item(key)? else {
            return Ok(false);
        };
        Ok(value.is_truthy()? && value.str()?.as_any().eq(expected)?)
    };
    let expected = if private { "user" } else { "tenant" };
    Ok(employee_execution(meta, long_term)?
        && identity("employee_id", employee)?
        && identity("tenant_id", tenant)?
        && dict_field!(meta, "memory_scope").eq(expected)?
        && ((long_term && !private) || identity("user_id", viewer)?))
}

// The registered tool's write policy wins over any observation flags.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn employee_gate_action(write: bool, burn_in: bool, read_only: bool) -> &'static str {
    match (write, burn_in, read_only) {
        (true, _, _) => "code_write",
        (_, true, true) => "employee_read_only_observe",
        _ => "employee_execute",
    }
}

// Like Codex agent-roles, validate the role before dispatch. A tenant-bound
// card must supply its own identity, never inherit the requested name.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_identity_card<'py>(
    target: &Bound<'py, PyString>,
    loaded: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    use crate::memory_graph::object;
    let Ok(row) = loaded.cast::<PyDict>() else {
        return Ok(None);
    };
    let py = row.py();
    let id = dict_field!(row, "employee_id");
    let tenant = dict_field!(row, "tenant_id");
    let strip = intern!(py, "strip");
    if !id.is_exact_instance_of::<PyString>()
        || !id.call_method0(strip)?.eq(target)?
        || !(tenant.is_exact_instance_of::<PyString>() || tenant.is_exact_instance_of::<PyInt>())
    {
        return Ok(None);
    }
    let tenant = tenant.str()?.call_method0(strip)?;
    if !tenant.is_truthy()? {
        return Ok(None);
    }
    let card = object!(py; employee_id: target, tenant_id: tenant);
    for key in ["available", "timeout", "crash", "unrecoverable"] {
        match row.get_item(key)? {
            Some(flag) if flag.is_exact_instance_of::<PyBool>() => card.set_item(key, flag)?,
            Some(_) => return Ok(None),
            None => card.set_item(key, key == "available")?,
        }
    }
    Ok(Some(card))
}

pub(crate) const ID_KEYS: [&str; 4] = ["employee_id", "pack_id", "tool_name", "id"];

#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn requested_employee<'py>(params: &Bound<'py, PyDict>) -> PyResult<Bound<'py, PyAny>> {
    for key in ID_KEYS {
        if let Some(v) = params.get_item(key)? {
            if v.is_truthy()? {
                return v.str()?.call_method0(intern!(params.py(), "strip"));
            }
        }
    }
    Ok(PyString::new(params.py(), "").into_any())
}

// A nested argument wins over the same top-level argument. Dispatch removes
// its additional host-only controls after the shared projection.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_payload<'py>(params: &Bound<'py, PyDict>) -> PyResult<Bound<'py, PyDict>> {
    let payload = match crate::verification::child(params, "input")? {
        Some(input) => input.copy()?,
        None => PyDict::new(params.py()),
    };
    for (key, val) in params.iter() {
        if key
            .extract::<&str>()
            .is_ok_and(|k| ID_KEYS.contains(&k) || matches!(k, "task" | "user_request" | "input"))
        {
            continue;
        }
        if !payload.contains(&key)? {
            payload.set_item(key, val)?;
        }
    }
    Ok(payload)
}

// Codex core/src/agent/control/spawn.rs compares the recorded parent
// before resume. Historical links here are evidence only, never a grant.
pub fn historical_link<R: crate::context::View>(parent: &R, child: &R) -> Result<bool, R::Error> {
    if !parent.is_object()
        || !child.is_object()
        || !parent
            .field("task_id")?
            .same(&child.field("parent_task_id")?)?
    {
        return Ok(false);
    }
    for key in ["user_id", "tenant_id", "root_task_id"] {
        if !parent.field(key)?.same(&child.field(key)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}

pub fn continuity_scope<R: crate::context::View>(
    saved: &R,
    current: &R,
    plan: &R,
) -> Result<bool, R::Error> {
    if !crate::subtasks::authority(saved, current, true)? {
        return Ok(false);
    }
    for key in [
        "employee_id",
        "employee_tool_allowlist",
        "_employee_gate_contract",
        "workspace_root",
        "workspace_path",
    ] {
        if !saved.field(key)?.same(&current.field(key)?)? {
            return Ok(false);
        }
    }
    Ok(plan
        .field("employee_gate_contract")?
        .same(&current.field("_employee_gate_contract")?)?
        && plan
            .field("runtime_allowed_actions")?
            .same(&current.field("employee_tool_allowlist")?)?)
}

pub fn continuity_wait(status: &str) -> bool {
    status == "waiting_user"
        || (crate::task::WAITING.contains(&status) && !matches!(status, "paused" | "blocked"))
}

// Completion requires a non-empty active graph and independently scoped evidence.
// The host already removed only those replaced steps whose effects are settled.
pub fn continuity_receipt<R: crate::verification::Report>(
    status: &str,
    planned: &R,
    verified: &R,
    business: &R,
) -> Result<(bool, bool, bool), R::Error> {
    let completed = status == "completed"
        && planned.every(|step| {
            Ok(step
                .attribute("status")?
                .is_some_and(|v| matches!(v.string(), Some("completed" | "skipped"))))
        })?
        && verified.yes("accepted")?
        && crate::verification::business_completion(verified)?
        && business.yes("success")?;
    let independent = completed
        && verified
            .field("independently_verified_steps")?
            .index(planned.observed_size()?)?;
    let accepted =
        completed || matches!(status, "running" | "queued" | "paused") || continuity_wait(status);
    Ok((accepted, completed, independent))
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_continuity_scope<'py>(
    saved: &Bound<'py, PyAny>,
    current: &Bound<'py, PyAny>,
    plan: &Bound<'py, PyAny>,
) -> PyResult<bool> {
    continuity_scope(saved, current, plan)
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_continuity_receipt<'py>(
    status: &str,
    planned: &Bound<'py, PyAny>,
    verified: &Bound<'py, PyAny>,
    business: &Bound<'py, PyAny>,
) -> PyResult<(bool, bool, bool)> {
    continuity_receipt(status, planned, verified, business)
}

#[cfg(feature = "python")]
#[pyfunction]
fn bound_task_parent<'py>(
    state: &Bound<'py, PyAny>,
    child: &Bound<'py, PyDict>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let tasks = state.get_item("tasks")?.cast_into::<PyDict>()?;
    let Some(parent) = tasks.get_item(dict_field!(child, "parent_task_id"))? else {
        return Ok(None);
    };
    if !historical_link(&parent, child.as_any())? {
        return Ok(None);
    }
    let ids = dict_field!(parent.cast::<PyDict>()?, "child_task_ids");
    Ok((ids.is_truthy()? && ids.contains(dict_field!(child, "task_id"))?).then_some(parent))
}

#[cfg(feature = "python")]
#[pyfunction]
fn bound_task_children<'py>(
    state: &Bound<'py, PyAny>,
    parent: &Bound<'py, PyDict>,
) -> PyResult<(Vec<Bound<'py, PyAny>>, usize)> {
    let Ok(ids) = dict_field!(parent, "child_task_ids").cast_into::<PyList>() else {
        return Ok((vec![], 1));
    };
    let tasks = state.get_item("tasks")?.cast_into::<PyDict>()?;
    let seen = PySet::empty(state.py())?;
    let mut children = Vec::with_capacity(ids.len());
    for id in &ids {
        if !id.is_instance_of::<PyString>() || !id.is_truthy()? || seen.contains(&id)? {
            continue;
        }
        seen.add(&id)?;
        if let Some(child) = tasks.get_item(&id)? {
            if historical_link(parent.as_any(), &child)?
                && dict_field!(child.cast::<PyDict>()?, "task_id").eq(id)?
            {
                children.push(child);
            }
        }
    }
    let unavailable = ids.len() - children.len();
    Ok((children, unavailable))
}

#[cfg(feature = "python")]
#[pyfunction]
fn employee_historical_task<'py>(task: &Bound<'py, PyDict>) -> PyResult<Bound<'py, PyDict>> {
    Ok(crate::memory_graph::object!(task.py(),task;
        task_id,parent_task_id,child_task_ids,root_task_id,conversation_id,tenant_id,user_id,
        owner_employee,holder_employee,goal,conditions,constraints,business_data,requirements,
        status,error_code,error_message,retry_count,context_version,context_snapshot,completed_steps,
        remaining_steps,confirmed_facts,speculative,rejected_claims,prior_results,result_payload,
        aggregate,completion_condition,handoff_ids,steps,compression_strategy,compression_count,compressed_summary))
}

/// Preserve output order and the two independent character budgets. A missing
/// output list is different from an empty one, which has no handler evidence.
pub fn handler_summary<V: crate::context::View>(
    result: &V,
    mut emit: impl FnMut(Option<V>, V, usize) -> Result<usize, V::Error>,
) -> Result<Option<V>, V::Error> {
    let outputs = result.field("outputs")?;
    let Some(rows) = outputs.list() else {
        let summary = result.field("summary")?;
        return Ok(summary.truthy()?.then_some(summary));
    };
    let mut remaining: usize = 1200;
    for row in rows.filter(V::is_object) {
        for key in ["output", "summary", "error"] {
            let value = row.field(key)?;
            if value.truthy()? {
                let used = emit(row.get("handler")?, value, remaining)?;
                if used >= remaining {
                    return Ok(None);
                }
                remaining -= used;
                break;
            }
        }
    }
    Ok(None)
}

#[cfg(feature = "python")]
#[pyfunction]
fn summarize_employee_result<'py>(result: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    // JSON escapes can leave lone surrogates. Slice host Unicode without UTF-8 conversion.
    use pyo3::types::PySlice;
    let py = result.py();
    let mut parts = Vec::new();
    let mut separator = "";
    let fallback = handler_summary(result, |name, text, remaining| {
        let handler = name.unwrap_or_else(|| intern!(py, "?").clone().into_any());
        let slice = |limit: usize| PySlice::new(py, 0, limit as isize, 1);
        let name = handler.str()?.get_item(slice(remaining))?;
        let output = text.str()?.get_item(slice(remaining.min(300)))?;
        let part = intern!(py, "{}[{}] {}")
            .call_method1("format", (separator, name, output))?
            .get_item(slice(remaining))?;
        separator = " | ";
        let used = part.len()?;
        parts.push(part);
        Ok(used)
    })?;
    match fallback {
        Some(value) => Ok(value.str()?.into_any()),
        None => intern!(py, "").call_method1("join", (parts,)),
    }
}

// Codex agent/status.rs retains the original terminal error. XCAGI also
// distinguishes a denied operation from a failure during cognition.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_failure<'py>(
    employee_id: &Bound<'py, PyAny>,
    pack: &Bound<'py, PyDict>,
    task: &Bound<'py, PyAny>,
    handlers: &Bound<'py, PyAny>,
    evidence: &Bound<'py, PyDict>,
    blocked: bool,
    timing: (f64, Bound<'py, PyString>),
) -> PyResult<Bound<'py, PyDict>> {
    use crate::memory_graph::object;
    let py = pack.py();
    let pack =
        object!(py; id: pack.as_any().get_item("pack_id")?, version: pack.get_item("version")?);
    let detail = object!(py; task: task, handlers: handlers, outputs: PyList::empty(py));
    let result = object!(py;
        employee_id: employee_id, pack: pack, duration_ms: timing.0,
        result: &detail, executed_at: timing.1, success: false,
    );
    if blocked {
        detail.set_item("summary", "blocked by risk middleware")?;
        detail.set_item("risk_gate", evidence)?;
        result.set_item("blocked_by_risk_gate", true)?;
    } else {
        let error = dict_field!(evidence, "error");
        detail.set_item("summary", "cognition failed")?;
        detail.set_item("cognition_error", &error)?;
        let message = if error.is_truthy()? {
            error.str()?
        } else {
            intern!(py, "employee cognition failed").clone()
        };
        result.set_item("error", message)?;
        for key in ["error_code", "retryable"] {
            result.set_item(key, evidence.get_item(key)?)?;
        }
    }
    Ok(result)
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    continuity::register(m)?;
    knowledge::register(m)?;
    slots::register(m)?;
    dispatch::register(m)?;
    m.add_class::<workspace::EmployeePathGlob>()?;
    native_functions!(m;
        workspace::employee_glob_pattern, workspace::employee_workspace_paths,
        employee_needs_translation, employee_pack_match, employee_schedule, employee_gate_action,
        employee_identity_card, employee_failure, summarize_employee_result,
        employee_action_bindings, employee_continuity_scope, employee_continuity_receipt,
        bound_task_parent, bound_task_children, employee_historical_task,
    )?;
    let waits = crate::task::WAITING
        .into_iter()
        .chain(["waiting_user"])
        .filter(|state| continuity_wait(state));
    m.add(
        "EMPLOYEE_CONTINUITY_WAITING",
        pyo3::types::PyFrozenSet::new(m.py(), waits)?,
    )?;
    native_functions!(m;
        employee_cron_settled, employee_cron_state, employee_cron_deadline, py_cron_window,
        employee_cron_admission, employee_cron_tick, employee_cron_incident, requested_employee,
        employee_payload,
    )?;
    m.add("EMPLOYEE_MEMORY_PREFIX", MEMORY_PREFIX)?;
    native_functions!(m;
        employee_memory_owner, employee_run_source, employee_memory_matches,
        employee_observation_scope, employee_observation, employee_handoff_actions, employee_handoff_grants,
        employee_handoff_pending, employee_tool_intersection, employee_default_tools,
        employee_explicit_tools, employee_read_only,
        employee_conversation, employee_flag, memory_options, perception_file,
        perception_options,
    )
}

#[test]
fn handoff_cannot_widen_live_grants_or_drop_ungranted_actions() {
    let grant = |token: &str, legacy| {
        employee_handoff_actions(
            vec!["db.read".into(), "db.write".into()],
            vec![token.into()],
            legacy,
        )
    };
    assert!(grant("db.read", true).is_none());
    assert!(grant("*", false).is_none());
    assert_eq!(grant("*", true).unwrap(), grant("db", false).unwrap());
    assert!(employee_handoff_actions(vec!["db.read.all".into()], vec!["*".into()], true).is_none());
    assert!(employee_handoff_pending("waiting_approval"));
    assert!(!employee_handoff_pending("blocked"));
}

#[test]
fn memory_is_private_by_default_and_modality_order_is_stable() {
    assert_eq!(memory_options("off", "tenant", true), (false, false, true));
    assert_eq!(
        memory_options("session", "shared", true),
        (true, true, true)
    );
    assert_eq!(
        perception_options("image", [true, true, false]),
        ("image", vec!["document", "image", "text"])
    );
}

#[test]
fn cron_incident_needs_evidence_and_throttles_only_the_notice() {
    use employee_cron_incident as decide;
    assert_eq!(decide(false, true, true, None), (false, false));
    assert_eq!(decide(true, true, true, None), (true, false));
    assert_eq!(decide(true, false, false, None), (false, false));
    assert_eq!(decide(true, true, false, Some(299.999999)), (true, false));
    assert_eq!(decide(true, true, false, Some(300.0)), (true, true));
}

#[test]
fn cron_keeps_order_and_rechecks_admission_only() {
    let rows = [("b", 0), ("later", 1), ("a", -1)];
    let visit = |waiting| {
        employee_cron_window(
            rows.into_iter().map(Ok::<_, ()>),
            waiting,
            |t| Ok(*t <= 0),
            |t, x| Ok(t < x),
        )
        .unwrap()
    };
    assert_eq!(visit(false), (None, vec!["b", "a"]));
    assert_eq!(visit(true).0, Some(0));
    let tick = |counts| employee_cron_tick(true, false, counts, 0);
    assert_eq!(tick((2, 1, 1)), (false, false, false, 1, 1, 15));
    assert_eq!(tick((2, 2, 1)), (true, true, false, 0, 0, 0));
    assert_eq!(tick((2, 2, 2)), (true, true, true, 0, 0, 0));
    assert_eq!(
        employee_cron_admission(true, false, 1, true, 5),
        (false, false, 6, 300)
    );
    assert_eq!(
        employee_cron_admission(true, false, 0, false, 2),
        (true, false, 0, 0)
    );
    assert_eq!(
        employee_cron_admission(false, true, 0, true, 2),
        (false, false, 2, 0)
    );
}
