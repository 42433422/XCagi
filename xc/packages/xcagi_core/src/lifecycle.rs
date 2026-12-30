//! Codex thread_history.rs projects starts and completions onto one item.
//! XCAGI additionally binds each phase to its first authenticated receipt.
use crate::{
    context::{Meter, View},
    ITEM_ENDS, TURN_ENDS,
};

mod control;
mod requests;
#[cfg(feature = "python")]
mod trace;
pub use control::*;
#[cfg(feature = "python")]
pub(crate) use requests::host::{bound_queue_turn, interrupted_queue_receipt};
pub use requests::{queue_worker_turn, runtime_request_key};

pub const PROTOCOL: &str = "xiaox.lifecycle.v1";
pub const METHODS: [&str; 4] = [
    "turn/started",
    "turn/completed",
    "item/started",
    "item/completed",
];
const BAD_ID: &str = "运行事件缺少有效的原生身份";
const BAD_STATUS: &str = "运行事件状态与生命周期不一致";

#[cfg_attr(feature = "python", pyo3::pyfunction(name = "valid_native_identity"))]
pub fn valid_identity(id: &str) -> bool {
    !crate::recovery::blank(id) && id.chars().take(257).count() <= 256
}

/// Read-only replay of a single thread/turn. Unlike live TurnItems, a
/// completion without a pending start is evidence of a gap, even on replay.
#[derive(Default)]
#[cfg_attr(feature = "python", pyo3::pyclass(module = "xcagi_core"))]
pub struct ObservationTurn {
    started: bool,
    completed: bool,
    pending: std::collections::HashSet<usize>,
}

#[cfg_attr(feature = "python", pyo3::pymethods)]
impl ObservationTurn {
    #[cfg(feature = "python")]
    #[new]
    fn new() -> Self {
        Self::default()
    }

    pub fn complete(&self) -> bool {
        self.completed
    }

    pub fn advance(&mut self, kind: &str, item: usize, interrupted: bool) -> Vec<&'static str> {
        let mut faults = Vec::new();
        if kind == "runtime.xiaox.turn.started" {
            if self.started {
                faults.push("turn_duplicate_start");
            }
            self.started = true;
            return faults;
        }
        if !self.started {
            faults.push("turn_start_missing");
        }
        if self.completed {
            faults.push("event_after_turn_completion");
        }
        match kind {
            "runtime.xiaox.turn.completed" => {
                self.completed = true;
                if interrupted {
                    self.pending.clear();
                } else if !self.pending.is_empty() {
                    faults.push("item_completion_missing");
                }
            }
            "runtime.xiaox.item.started" => {
                self.pending.insert(item);
            }
            "runtime.xiaox.item.completed" if !self.pending.remove(&item) => {
                faults.push("item_start_missing");
            }
            _ => {}
        }
        faults
    }
}

/// Live bodies and the immutable SQL projection share a single identity and
/// phase contract. A journal entry never contains the original private body.
#[derive(Debug)]
pub struct Fact<V> {
    pub method: &'static str,
    pub thread: V,
    pub turn: V,
    pub item: Option<V>,
    pub kind: Option<V>,
    pub status: &'static str,
    pub body: Option<V>,
}

pub fn observation<V: crate::context::View>(
    event: &V,
    replay: bool,
) -> Result<Result<Fact<V>, &'static str>, V::Error> {
    let reject = |reason| Ok(Err(reason));
    let name = event.field("method")?;
    let Some(method) = METHODS.into_iter().find(|m| Some(*m) == name.string()) else {
        return reject("不支持的运行生命周期事件");
    };
    let thread = event.field("thread_id")?;
    let turn = event.field("turn_id")?;
    let valid = |value: &V| value.string().is_some_and(valid_identity);
    if !valid(&thread) || !valid(&turn) {
        return reject(BAD_ID);
    }
    let is_item = method.starts_with("item/");
    let mut item = event.field("item_id")?;
    let (body, kind, status) = if replay {
        if !event.field("protocol")?.equals(PROTOCOL)?
            || !event
                .field("receipt_digest")?
                .string()
                .is_some_and(crate::digest_text)
        {
            return reject("新增运行事件缺少原始回执摘要");
        }
        let kind = event.field("item_type")?;
        if !is_item && (!item.is_null() || !kind.is_null()) {
            return reject(BAD_ID);
        }
        (None, kind, Some(event.field("status")?))
    } else {
        let payload = event.get("payload")?;
        if payload.as_ref().is_some_and(|v| !v.is_object()) {
            return reject("运行事件内容无效");
        }
        let payload = payload.unwrap_or_else(|| event.null());
        for (key, id) in [("threadId", &thread), ("turnId", &turn)] {
            if let Some(value) = payload.get(key)? {
                if !value.same(id)? {
                    return reject("运行事件的内外身份不一致");
                }
            }
        }
        let raw = payload.get(if is_item { "item" } else { "turn" })?;
        if raw.as_ref().is_some_and(|v| !v.is_object()) {
            return reject("运行事件的原生记录无效");
        }
        let native = raw.clone().unwrap_or_else(|| event.null());
        let id = native.get("id")?;
        if is_item {
            if !item.truthy()? {
                item = id.clone().unwrap_or_else(|| event.null());
            }
            if !valid(&item) {
                return reject(BAD_ID);
            }
            if let Some(outer) = payload.get("itemId")? {
                if !outer.same(&item)? {
                    return reject("运行事件的条目标识不一致");
                }
            }
        }
        if let Some(id) = id {
            if !id.same(if is_item { &item } else { &turn })? {
                return reject("运行事件的原生记录身份不一致");
            }
        }
        let kind = if is_item {
            native.field("type")?
        } else {
            event.null()
        };
        let status = native.get("status")?;
        (raw, kind, status)
    };
    if is_item && ((replay && !valid(&item)) || !valid(&kind)) {
        return reject(BAD_ID);
    }
    let status = status.as_ref().map(|v| v.string().unwrap_or_default());
    let Some(status) = crate::observation_status(
        kind.string().unwrap_or("turn"),
        method.ends_with("/started"),
        status,
    ) else {
        return reject(BAD_STATUS);
    };
    Ok(Ok(Fact {
        method,
        thread,
        turn,
        item: is_item.then_some(item),
        kind: is_item.then_some(kind),
        status,
        body,
    }))
}

#[test]
fn replay_keeps_item_identity_and_requires_the_original_digest() {
    use serde_json::json;
    let mut event = json!({"method":"item/completed","thread_id":"t","turn_id":"r","item_id":"i","item_type":"agentMessage","status":"completed","receipt_digest":"0".repeat(64),"protocol":PROTOCOL});
    assert!(observation(&&event, true).unwrap().is_ok());
    for key in [
        "receipt_digest",
        "item_id",
        "item_type",
        "status",
        "protocol",
    ] {
        let old = event[key].take();
        assert!(observation(&&event, true).unwrap().is_err());
        event[key] = old;
    }
    event["payload"] = json!({"item":{"type":"agentMessage","id":"i"}});
    let fact = observation(&&event, false).unwrap().unwrap();
    assert_eq!(fact.status, "completed");
    event["payload"]["item"]["status"] = json!(null);
    assert!(observation(&&event, false).unwrap().is_err());
}

/// Called for both live observations and persisted journal replay. The host
/// verifies identity before this decision and applies changes in its SQL CAS.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn receipt_transition(
    started: bool,
    kind: Option<&str>,
    turn: &str,
    current: &str,
    status: &str,
    digest: &str,
    prior: Option<&str>,
) -> &'static str {
    if let Some(first) = prior {
        // An evolving message draft is never evidence of delivery.
        return if first == digest || (started && kind == Some("agentMessage")) {
            "unchanged"
        } else {
            "conflict"
        };
    }
    if started && (ITEM_ENDS.contains(&current) || TURN_ENDS.contains(&turn)) {
        return "unchanged";
    }
    match crate::observation_status(kind.unwrap_or("turn"), started, Some(status)) {
        Some("inProgress") => "running",
        Some(terminal) => terminal,
        None => "conflict",
    }
}

/// Codex thread_history::handle_turn_complete resolves an exact turn before
/// updating its items. Both live events and SQL replay check the same host
/// intent here. No missing item or turn is materialized on refusal.
pub struct Intent<V> {
    pub generation: V,
    pub host_attempt: V,
}

impl<V: Meter> Intent<V> {
    fn authorized(&self, metadata: &V) -> Result<bool, V::Error> {
        Ok(self.generation.clone().count(1)?.is_some()
            && metadata.field("generation")?.same(&self.generation)?)
    }

    fn matches(&self, row: &V) -> Result<bool, V::Error> {
        Ok(row.field("generation")?.same(&self.generation)?
            && row.field("host_attempt")?.same(&self.host_attempt)?)
    }

    pub fn admission(
        &self,
        metadata: &V,
        settled: impl FnOnce() -> Result<(), V::Error>,
    ) -> Result<Option<&'static str>, V::Error> {
        let host = self.host_attempt.clone().count(1)?;
        let (true, Some(host)) = (self.authorized(metadata)?, host) else {
            return Ok(Some("宿主轮次意图与原运行授权不一致"));
        };
        let prior = metadata.field("runtime_attempt")?;
        if prior.truthy()? {
            settled()?;
            if prior.field("generation")?.same(&self.generation)? {
                let previous = prior.field("host_attempt")?.count(0)?;
                if !matches!(previous, Some(ref last) if V::compare(last,&host)?.is_lt()) {
                    return Ok(Some("原宿主轮次已经派发，不能重复启动"));
                }
            }
        }
        Ok(None)
    }

    pub fn refusal(
        &self,
        metadata: &V,
        fact: &V,
        version: &V,
        lookup: impl Fn(&V, &V) -> Result<V, V::Error>,
    ) -> Result<Option<&'static str>, V::Error> {
        if !self.authorized(metadata)? {
            return Ok(Some("原运行授权代次已变化"));
        }
        let thread = fact.field("thread_id")?;
        if !metadata.field("thread_id")?.same(&thread)? {
            return Ok(Some("运行事件不属于原任务会话"));
        }
        if self.host_attempt.clone().count(1)?.is_none() {
            return Ok(Some("宿主补偿次数无效"));
        }
        let attempt = metadata.field("runtime_attempt")?;
        if attempt.truthy()? && !self.matches(&attempt)? {
            return Ok(Some("运行事件与当前宿主派发意图不一致"));
        }
        let original = attempt.field("turn_id")?;
        let id = fact.field("turn_id")?;
        if !(original.is_null() || original.equals("")? || original.same(&id)?) {
            return Ok(Some("同一宿主派发意图不能绑定另一个原生轮次"));
        }
        let Some(ledger) = metadata.get("lifecycle")? else {
            return Ok(None);
        };
        if !ledger.field("version")?.same(version)? {
            return Ok(Some("原运行事件协议版本不受支持"));
        }
        let turns = ledger.field("turns")?;
        let turn = lookup(&turns, &id)?;
        if turn.is_null() {
            let active = lookup(&turns, &metadata.field("turn_id")?)?;
            if active.field("state")?.equals("running")?
                && active.field("generation")?.same(&self.generation)?
            {
                return Ok(Some("原生轮次尚未结束，不能绑定另一轮次"));
            }
        } else if !turn.field("thread_id")?.same(&thread)? || !self.matches(&turn)? {
            return Ok(Some("原生轮次不能改变会话、授权代次或宿主补偿身份"));
        } else {
            let key = fact.field("item_id")?;
            if !key.is_null() {
                let item = lookup(&turn.field("items")?, &key)?;
                if !item.is_null() && !item.field("type")?.same(&fact.field("item_type")?)? {
                    return Ok(Some("原生条目身份不能改变类型"));
                }
            }
        }
        Ok(None)
    }
}

/// Only counts original tool terminal receipts, never derived interruptions.
pub fn stage_summary<V: View>(fact: &V, target: &V) -> Result<String, V::Error> {
    if !fact.field("method")?.equals("turn/completed")? {
        return Ok(String::new());
    }
    let status = match fact.field("status")?.string() {
        Some("completed") => "已结束",
        Some("failed") => "执行失败",
        Some("interrupted") => "已中断",
        _ => return Ok(String::new()),
    };
    let mut counts = Ok((0usize, 0usize));
    target.field("items")?.visit_children(|item| {
        if let Ok((total, completed)) = counts {
            counts = item.field("type").and_then(|kind| {
                if !kind.equals("mcpToolCall")? {
                    return Ok((total, completed));
                }
                let done = item.field("native_status")?.equals("completed")?;
                Ok((total + 1, completed + usize::from(done)))
            });
        }
    });
    let (total, completed) = counts?;
    Ok(format!(
        "阶段性总结：本轮模型{status}。截至本轮回执，已观察到 \
                {total} 项工具调用，其中 {completed} 项报告完成。\
                工具报告不代表业务成功，最终结果仍须依据原任务回执核对。"
    ))
}

#[test]
fn only_the_bound_attempt_can_advance_or_claim_a_tool() {
    use serde_json::{json, Value};
    let one = json!(1);
    let intent = Intent {
        generation: &one,
        host_attempt: &one,
    };
    let turn = json!({"generation":1,"host_attempt":1,"thread_id":"t","state":"running",
        "items":{"m":{"type":"mcpToolCall","state":"interrupted"},"r":{"type":"mcpToolCall",
        "native_status":"completed"},"a":{"type":"agentMessage","native_status":"completed"}}});
    let mut ledger = json!({"generation":1,"thread_id":"t","turn_id":"r",
        "runtime_attempt":{"generation":1,"host_attempt":1,"turn_id":"r"},
        "lifecycle":{"version":1,"turns":{"r":turn}}});
    let mut fact = json!({"thread_id":"t","turn_id":"r","item_id":"m","item_type":"mcpToolCall","method":"item/completed"});
    let accepts = |ledger: &Value, fact: &Value| {
        intent
            .refusal(&ledger, &fact, &&one, |rows, key| {
                Ok(&rows[key.as_str().unwrap()])
            })
            .unwrap()
            .is_none()
    };
    assert!(accepts(&ledger, &fact));
    assert!(stage_summary(&&fact, &&turn).unwrap().is_empty());
    for key in ["thread_id", "turn_id", "item_type"] {
        let original = fact[key].take();
        fact[key] = json!("other");
        assert!(!accepts(&ledger, &fact));
        fact[key] = original;
    }
    assert!(intent.admission(&&ledger, || Ok(())).unwrap().is_some());
    ledger["runtime_attempt"] = Value::Null;
    fact["turn_id"] = json!("other");
    assert!(!accepts(&ledger, &fact));
    let summary = stage_summary(
        &&json!({"method":"turn/completed","status":"failed"}),
        &&turn,
    )
    .unwrap();
    assert!(summary.contains("2 项工具调用，其中 1 项报告完成"));
    assert_eq!(
        receipt_transition(
            true,
            Some("mcpToolCall"),
            "failed",
            "unknown",
            "inProgress",
            "x",
            None
        ),
        "unchanged"
    );
}

/// Terminal retries can reopen work, never another run or a delivered step.
/// The host revalidates both plans against today's tool and approval registry.
pub fn retry_error<R: crate::dimensions::RunData, I: crate::history::Index<R, R, R::Error>>(
    run: &R,
    previous: &R,
    index: impl Fn() -> I,
    check: impl Fn(&R) -> Result<String, R::Error>,
    snapshot: impl Fn(&R) -> Result<R, R::Error>,
) -> Result<String, R::Error> {
    const CHANGED: &str = "续跑不能更改原任务或计划";
    const RESET: &str = "续跑不能重置已完成步骤的回执";
    let status = previous.attr("status")?;
    if !retryable_run(&status)? || !run.attr("status")?.equals("queued")? {
        return Ok("任务状态不允许安全续跑".into());
    }
    for original in [previous, run] {
        let error = check(original)?;
        if !error.is_empty() {
            return Ok(error);
        }
    }
    for field in ["run_id", "user_id", "created_at"] {
        if run.attr(field)?.different(&previous.attr(field)?)? {
            return Ok(CHANGED.into());
        }
    }
    if run
        .attr("metadata")?
        .field("plan")?
        .different(&previous.attr("metadata")?.field("plan")?)?
    {
        return Ok(CHANGED.into());
    }
    let mut candidates = index();
    let mut originals = index();
    for (steps, table) in [(run, &mut candidates), (previous, &mut originals)] {
        for step in steps.attr("steps")?.entries()? {
            let step = step?;
            let id = step.attr("step_id")?;
            if table.has(&id)? {
                return Ok(RESET.into());
            }
            table.put(id, step)?;
        }
    }
    if candidates.size() != originals.size() {
        return Ok(RESET.into());
    }
    for step in previous.attr("steps")?.entries()? {
        let step = step?;
        let Some(current) = candidates.lookup(&step.attr("step_id")?)? else {
            return Ok(RESET.into());
        };
        if !crate::plan::same_call(&step, &current)? {
            return Ok(RESET.into());
        }
        for field in ["node_id", "risk", "idempotent"] {
            if step.attr(field)?.different(&current.attr(field)?)? {
                return Ok(RESET.into());
            }
        }
        let status = step.attr("status")?;
        status.hash_check()?;
        if matches!(status.string(), Some("completed" | "skipped"))
            && snapshot(&current)?.different(&snapshot(&step)?)?
        {
            return Ok(RESET.into());
        }
    }
    Ok(String::new())
}

pub type CancelPath = Vec<(String, String)>;

/// Codex agent/control/runtime_context.rs walks the live descendant stack.
/// Recheck saved edges on restart, as in agent/control/resume.rs. Children are
/// read from the original bound links and cancelled before saving the cursor.
pub fn cancel_path<R, E>(
    mut stack: CancelPath,
    limits: (usize, usize),
    current: impl Fn() -> Result<bool, E>,
    get: impl Fn(&str) -> Result<R, E>,
    children: impl Fn(&R) -> Result<Vec<String>, E>,
    bound: impl Fn(&R, &R) -> Result<bool, E>,
    cancel: impl Fn(&str) -> Result<(), E>,
) -> Result<Option<CancelPath>, E>
where
    E: From<CancelDepth>,
{
    for i in 1..stack.len() {
        if !bound(&get(&stack[i - 1].0)?, &get(&stack[i].0)?)? {
            stack.truncate(i);
            break;
        }
    }
    for _ in 0..limits.0 {
        let Some((id, after)) = stack.last_mut() else {
            break;
        };
        if !current()? {
            return Ok(None);
        }
        let parent = get(id)?;
        let Some(next) = children(&parent)?
            .into_iter()
            .filter(|x| x.as_str() > after.as_str())
            .min()
        else {
            stack.pop();
            continue;
        };
        *after = next.clone();
        let child = get(&next)?;
        if stack.iter().any(|(id, _)| id == &next) || !bound(&parent, &child)? {
            continue;
        }
        if stack.len() >= limits.1 {
            return Err(CancelDepth.into());
        }
        cancel(&next)?;
        stack.push((next, String::new()));
    }
    Ok(Some(stack))
}

#[derive(Debug)]
pub struct CancelDepth;

#[test]
fn retry_preserves_completed_receipts() {
    use serde_json::json;
    let prior = json!({"status":"blocked","steps":[{"step_id":"s","node_id":"n","status":"completed",
        "tool_id":"db","action":"read","params":{},"depends_on":[],"risk":"low","idempotent":true,"output":1}]});
    let mut next = prior.clone();
    next["status"] = json!("queued");
    let check = |next: &serde_json::Value| {
        retry_error(
            &next,
            &&prior,
            indexmap::IndexMap::new,
            |_| Ok(String::new()),
            |v| Ok(*v),
        )
        .unwrap()
    };
    assert!(check(&next).is_empty());
    next["steps"][0]["output"] = json!(2);
    assert!(!check(&next).is_empty());
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::verification::Row;
    use pyo3::{intern, prelude::*, types::PyDict};

    type Obj<'py> = Bound<'py, PyAny>;
    #[pyfunction]
    fn control_conflict(run: &Obj<'_>, action: &str) -> PyResult<Option<&'static str>> {
        command_conflict(run, action)
    }
    #[pyfunction]
    fn control_stops_execution(command: &Obj<'_>) -> PyResult<bool> {
        Ok(command.is_truthy()? && active_control(command)?)
    }
    #[pyfunction(signature=(command,action,command_id=None))]
    fn matches_control<'py>(
        command: &Obj<'py>,
        action: &str,
        command_id: Option<&Obj<'py>>,
    ) -> PyResult<bool> {
        if command.is_none() {
            return Ok(false);
        }
        let py = command.py();
        if let Some(expected) = command_id {
            if !command.getattr(intern!(py, "command_id"))?.eq(expected)? {
                return Ok(false);
            }
        }
        Ok(command.getattr(intern!(py, "action"))?.eq(action)? && active_control(command)?)
    }
    // Admission and post-read rebase use the same transition table. Legacy
    // values require the host's normalization and typed exception.
    fn permits(status: &Obj<'_>, target: &str, transition: &Obj<'_>) -> PyResult<bool> {
        match status
            .cast_exact::<pyo3::types::PyString>()
            .ok()
            .and_then(|s| s.to_str().ok())
            .and_then(|s| crate::task::adapted_task_transition("agent", s, target, false))
        {
            Some(allowed) => Ok(allowed),
            None => transition.call1(("agent", status, target))?.is_truthy(),
        }
    }

    #[pyfunction]
    fn control_rebase<'py>(
        run: &Obj<'py>,
        command: &Obj<'py>,
        action: &str,
        command_id: &Obj<'py>,
        transition: &Obj<'py>,
    ) -> PyResult<bool> {
        if !matches_control(command, action, Some(command_id))? {
            return Ok(false);
        }
        let status = run.getattr("status")?;
        let target = if action == "cancel" {
            "cancelled"
        } else {
            "paused"
        };
        Ok(!control::terminal(&status)? && permits(&status, target, transition)?)
    }

    // Codex interrupt_spawned_agent observes status before dispatch. XCAGI must
    // also repair an earlier projection and honour the original cancel command.
    #[pyfunction]
    fn control_request<'py>(
        status: &Obj<'py>,
        cancel: bool,
        command_id: &Obj<'py>,
        current: &Obj<'py>,
        transition: &Obj<'py>,
    ) -> PyResult<(&'static str, Option<Obj<'py>>)> {
        let target = if cancel { "cancelled" } else { "paused" };
        let repair = status.eq(target)?;
        if !repair {
            if cancel {
                status.hash()?;
            }
            if !permits(status, target, transition)? {
                return Ok(("ignore", None));
            }
        }
        let phase = if repair { "repair" } else { "apply" };
        if cancel {
            let command = current.call0()?;
            let expected = command_id.is_truthy()?.then_some(command_id);
            if matches_control(&command, "cancel", expected)? {
                return Ok((phase, Some(command)));
            }
            if expected.is_some() {
                return Ok(("ignore", None));
            }
        }
        Ok((phase, None))
    }
    // A live worker must see its own command via the existing run fence.
    // Return its pending receipt without saving the caller's stale snapshot.
    #[pyfunction]
    fn request_run_control<'py>(
        run: &Obj<'py>,
        action: &str,
        actor: &Obj<'py>,
        id: &Obj<'py>,
        current: &Obj<'py>,
        create: &Obj<'py>,
        transition: &Obj<'py>,
    ) -> PyResult<(&'static str, Option<Obj<'py>>)> {
        let status = run.getattr("status")?;
        let (phase, command) =
            control_request(&status, action == "cancel", id, current, transition)?;
        if phase != "apply" {
            return Ok((phase, command));
        }
        let command = match command {
            Some(c) => c,
            None => create.call0()?,
        };
        let meta = run.getattr("metadata")?;
        let execution = meta.field("execution")?;
        if execution.is_instance_of::<PyDict>() && execution.field("state")?.eq("active")? {
            meta.set_item("control_request", crate::memory_graph::object!(run.py();
                action: action, status: "requested", requested_by: actor, command_id: command.getattr("command_id")?))?;
            return Ok(("ignore", None));
        }
        Ok((phase, Some(command)))
    }
    #[pyfunction]
    fn control_phase<'py>(run: &Obj<'py>, command: &Obj<'py>) -> PyResult<&'static str> {
        command_phase(run, command)
    }
    #[pyfunction]
    fn control_result<'py>(
        run: &Obj<'py>,
        command: &Obj<'py>,
    ) -> PyResult<(Option<&'static str>, bool)> {
        command_result(run, command)
    }
    #[pyfunction]
    fn restore_cancellation(root: &str, saved: &Obj<'_>, depth: usize) -> PyResult<CancelPath> {
        restore_cancel(root, saved, depth)?.ok_or_else(|| {
            pyo3::exceptions::PyValueError::new_err("subtask_cancel_progress_invalid")
        })
    }
    #[pyfunction]
    fn restart_allowed<'py>(run: &Obj<'py>, retry: bool, blocked: &Obj<'py>) -> PyResult<bool> {
        restart(run, retry, || blocked.call1((run,))?.is_truthy())?
            .map_err(pyo3::exceptions::PyValueError::new_err)
    }

    #[pyfunction]
    fn continuation_requires_history<'py>(
        run: &Obj<'py>,
        context: &Obj<'py>,
        plan: &Obj<'py>,
        conversation: &str,
        session: bool,
        parent: &Obj<'py>,
        cron: &Obj<'py>,
    ) -> PyResult<bool> {
        history_lookup(
            run,
            context,
            plan,
            (conversation, session),
            |id| parent.call1((id,))?.extract(),
            || cron.call1((run, context, plan))?.is_truthy(),
            |task, workspace| {
                if !task.is_truthy()? {
                    return Ok(false);
                }
                let id = task.call_method1("get", ("task_id",))?;
                match workspace {
                    Some(space) => Ok(id.is_truthy()?
                        && space.is_truthy()?
                        && id.str()?.as_any().eq(space.str()?)?),
                    None => id.eq(conversation),
                }
            },
        )
    }

    #[pyfunction]
    fn rewind_continuation<'py>(run: &Obj<'py>, now: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
        let py = run.py();
        rewind(
            run,
            |step| {
                step.setattr(intern!(py, "status"), intern!(py, "pending"))?;
                step.setattr(intern!(py, "error"), "")?;
                step.setattr(intern!(py, "output"), PyDict::new(py))
            },
            |call| {
                let at = now.call0()?;
                call.setattr(intern!(py, "status"), intern!(py, "failed"))?;
                call.setattr(intern!(py, "error"), intern!(py, "worker_lease_expired"))?;
                call.setattr(intern!(py, "finished_at"), at)
            },
        )
    }
    // Retry preserves checkpoint-specific dispatch fields. An ordinary
    // resume never inherits the previous attempt's approval or worker.
    fn queue_resume<'py>(
        meta: &Obj<'py>,
        actor: &Obj<'py>,
        step: &Obj<'py>,
        now: Option<&Obj<'py>>,
        clock: &Obj<'py>,
    ) -> PyResult<()> {
        let py = meta.py();
        let dispatch = PyDict::new(py);
        if step.is_truthy()? {
            let prior = meta.field("dispatch")?;
            if prior.is_truthy()? {
                dispatch.call_method1(intern!(py, "update"), (prior,))?;
            }
        }
        let now = match now {
            Some(at) if at.is_truthy()? => at.clone(),
            _ => clock.call0()?,
        };
        dispatch.set_item(intern!(py, "state"), intern!(py, "queued"))?;
        dispatch.set_item(intern!(py, "approved_step_id"), step)?;
        dispatch.set_item(intern!(py, "requested_by"), actor)?;
        dispatch.set_item(intern!(py, "queued_at"), now)?;
        meta.set_item(intern!(py, "dispatch"), dispatch)
    }

    #[pyfunction]
    fn project_continuation<'py>(
        run: &Obj<'py>,
        actor: &Obj<'py>,
        reason: &Obj<'py>,
        step: &Obj<'py>,
        clock: &Obj<'py>,
    ) -> PyResult<()> {
        let py = run.py();
        let completed = rewind_continuation(run, clock)?;
        run.setattr(intern!(py, "status"), intern!(py, "queued"))?;
        run.setattr(intern!(py, "error"), "")?;
        let meta = run.getattr(intern!(py, "metadata"))?;
        queue_resume(&meta, actor, step, None, clock)?;
        meta.set_item(
            "recovery",
            crate::memory_graph::object!(run.py(); state: "safe_checkpoint_resume", reason: reason),
        )?;
        let data = crate::memory_graph::object!(run.py(); requested_by: actor, reason: reason, completed_step_ids: completed);
        run.call_method1(
            intern!(py, "add_event"),
            (
                intern!(py, "run.continuation_queued"),
                intern!(py, "保留已完成步骤，等待继续执行剩余安全步骤"),
                data,
            ),
        )?;
        Ok(())
    }

    #[pyfunction]
    fn project_run_resume<'py>(
        run: &Obj<'py>,
        command: &Obj<'py>,
        context: &Obj<'py>,
        queued: bool,
        now: &Obj<'py>,
        clock: &Obj<'py>,
    ) -> PyResult<()> {
        let py = run.py();
        let by = command.getattr(intern!(py, "requested_by"))?;
        let id = command.getattr(intern!(py, "command_id"))?;
        let meta = run.getattr(intern!(py, "metadata"))?;
        let state = if queued {
            intern!(py, "queued")
        } else {
            intern!(py, "running")
        };
        meta.set_item(intern!(py, "runtime_context"), context)?;
        meta.set_item(
            intern!(py, "control"),
            crate::memory_graph::object!(py; state: state, requested_by: &by, command_id: &id),
        )?;
        if queued && run.getattr(intern!(py, "status"))?.eq(state)? {
            queue_resume(&meta, &by, intern!(py, "").as_any(), Some(now), clock)?;
        }
        let data = crate::memory_graph::object!(py; requested_by: by, command_id: id);
        run.call_method1(
            intern!(py, "add_event"),
            (
                intern!(py, "run.resumed"),
                intern!(py, "Agent run 已恢复"),
                data,
            ),
        )?;
        Ok(())
    }

    #[pyfunction]
    fn safe_retry_error<'py>(
        run: &Obj<'py>,
        previous: &Obj<'py>,
        check: &Obj<'py>,
    ) -> PyResult<String> {
        super::retry_error(
            run,
            previous,
            || PyDict::new(run.py()),
            |r| check.call1((r,))?.extract(),
            |s| s.call_method0(intern!(s.py(), "to_dict")),
        )
    }

    impl From<CancelDepth> for PyErr {
        fn from(_: CancelDepth) -> Self {
            pyo3::exceptions::PyValueError::new_err(
                "subtask_cancel_ancestry_limit; ancestor control remains active",
            )
        }
    }
    #[pyfunction]
    fn cancellation_cursor<'py>(
        stack: CancelPath,
        limits: (usize, usize),
        current: &Obj<'py>,
        get: &Obj<'py>,
        children: &Obj<'py>,
        bound: &Obj<'py>,
        cancel: &Obj<'py>,
    ) -> PyResult<Option<CancelPath>> {
        cancel_path(
            stack,
            limits,
            || current.call0()?.is_truthy(),
            |id| get.call1((id,)),
            |parent| {
                if parent.is_none() {
                    Ok(vec![])
                } else {
                    children.call1((parent,))?.extract()
                }
            },
            |p, c| bound.call1((p, c))?.is_truthy(),
            |id| cancel.call1((id,)).map(drop),
        )
    }
    #[pyfunction]
    fn lifecycle_fact<'py>(
        event: &Row<'py>,
        snapshot: &Bound<'py, PyAny>,
    ) -> PyResult<(Row<'py>, Row<'py>)> {
        let py = event.py();
        let row =
            observation(event.as_any(), false)?.map_err(pyo3::exceptions::PyValueError::new_err)?;
        let native = match row.body {
            Some(source) => snapshot.call1((source,))?.cast_into::<PyDict>()?,
            None => PyDict::new(py),
        };
        native.set_item(intern!(py, "id"), row.item.as_ref().unwrap_or(&row.turn))?;
        native.set_item(intern!(py, "status"), row.status)?;
        let fact = crate::memory_graph::object!(py;
            protocol:PROTOCOL, method:row.method, thread_id:row.thread, turn_id:row.turn,
            item_id:row.item, item_type:row.kind, status:row.status);
        if dict_field!(event, "observation_source").eq(intern!(py, "native_snapshot"))? {
            fact.set_item(
                intern!(py, "observation_source"),
                intern!(py, "native_snapshot"),
            )?;
        }
        Ok((fact, native))
    }

    #[pyfunction]
    fn validate_lifecycle_fact(event: &Row<'_>) -> PyResult<()> {
        observation(event.as_any(), true)?.map_err(pyo3::exceptions::PyValueError::new_err)?;
        Ok(())
    }

    #[pyfunction]
    fn admit_lifecycle_attempt<'py>(
        metadata: &Row<'py>,
        generation: Bound<'py, PyAny>,
        host_attempt: Bound<'py, PyAny>,
        settled: &Bound<'py, PyAny>,
    ) -> PyResult<Option<&'static str>> {
        Intent {
            generation,
            host_attempt,
        }
        .admission(metadata.as_any(), || settled.call1((metadata,)).map(drop))
    }

    #[pyfunction]
    fn lifecycle_refusal<'py>(
        metadata: &Row<'py>,
        fact: &Row<'py>,
        generation: Bound<'py, PyAny>,
        host_attempt: Bound<'py, PyAny>,
    ) -> PyResult<Option<&'static str>> {
        Intent {
            generation,
            host_attempt,
        }
        .refusal(
            metadata.as_any(),
            fact.as_any(),
            &1u8.into_pyobject(metadata.py())?.into_any(),
            crate::agent_turn::read_field,
        )
    }

    #[pyfunction]
    fn lifecycle_summary<'py>(fact: &Row<'py>, target: &Row<'py>) -> PyResult<String> {
        stage_summary(fact.as_any(), target.as_any())
    }

    /// The host has authenticated this turn. A tool callback may have reached
    /// us before its native turn id, but only the same dispatch can claim it.
    #[pyfunction]
    fn project_native_receipt(
        fact: &Row<'_>,
        turn: &Row<'_>,
        target: &Row<'_>,
        ledger: &Row<'_>,
        attempt: &Row<'_>,
        metadata: &Row<'_>,
    ) -> PyResult<&'static str> {
        let py = fact.py();
        let method = dict_field!(fact, "method");
        let started = method.extract::<&str>()?.ends_with("/started");
        let phase = if started { "started" } else { "completed" };
        let previous = dict_field!(target, "state");
        let seen = dict_field!(target, "seen").cast_into::<PyDict>()?;
        let digest = dict_field!(fact, "receipt_digest");
        let status = dict_field!(fact, "status");
        let prior = seen.get_item(phase)?;
        let state = receipt_transition(
            started,
            fact.as_any()
                .get_item(intern!(py, "item_type"))?
                .extract()?,
            dict_field!(turn, "state").extract()?,
            previous.extract()?,
            status.extract()?,
            digest.extract()?,
            prior.as_ref().map(|v| v.extract()).transpose()?.flatten(),
        );
        if matches!(state, "unchanged" | "conflict") {
            return Ok(state);
        }
        let generation = dict_field!(turn, "generation");
        let host = dict_field!(turn, "host_attempt");
        if !attempt.is_empty() {
            let id = dict_field!(fact, "turn_id");
            attempt.set_item(intern!(py, "turn_id"), &id)?;
            if let Some(calls) = metadata.get_item(intern!(py, "calls"))? {
                let thread = dict_field!(fact, "thread_id");
                for (_, call) in calls.cast::<PyDict>()? {
                    let call = call.cast_into::<PyDict>()?;
                    if !dict_field!(&call, "turn_id").is_truthy()?
                        && dict_field!(&call, "generation").eq(&generation)?
                        && dict_field!(&call, "host_attempt").eq(&host)?
                        && dict_field!(&call, "thread_id").eq(&thread)?
                    {
                        call.set_item(intern!(py, "turn_id"), &id)?;
                    }
                }
            }
        }
        target.set_item(intern!(py, "state"), state)?;
        target.set_item(intern!(py, "native_status"), status)?;
        seen.set_item(phase, digest)?;
        if target.is(turn) && matches!(state, "failed" | "interrupted") {
            // Derived interruption must never fabricate a native item receipt.
            for (_, item) in dict_field!(turn, "items").cast::<PyDict>()? {
                if item.get_item(intern!(py, "state"))?.eq("running")? {
                    item.set_item(intern!(py, "state"), "interrupted")?;
                }
            }
        } else if dict_field!(turn, "state").eq("unknown")? {
            turn.set_item(intern!(py, "state"), "running")?;
        }
        let sequence = ledger.as_any().get_item(intern!(py, "sequence"))?.add(1)?;
        ledger.set_item(intern!(py, "sequence"), &sequence)?;
        fact.set_item(intern!(py, "sequence"), sequence)?;
        fact.set_item(intern!(py, "previous_status"), previous)?;
        fact.set_item(intern!(py, "next_status"), state)?;
        fact.set_item(intern!(py, "generation"), generation)?;
        fact.set_item(intern!(py, "host_attempt"), host)?;
        Ok(state)
    }

    // Codex binds completed items to their original turn. Require XCAGI's
    // call fingerprint and original child proof before considering its output.
    #[pyfunction]
    fn receipt_completion<'py>(
        row: &Row<'py>,
        peers: &Obj<'py>,
        read: bool,
        steps: &Bound<'py, pyo3::types::PyType>,
        digest: &Obj<'py>,
        navigation: &Obj<'py>,
        prerequisite: &Obj<'py>,
    ) -> PyResult<bool> {
        use crate::{
            envelopes::python_rows,
            outcomes::scan_error,
            runtime_receipts::receipt_agreement,
            verification::{business_completion, child, flag},
        };
        use pyo3::exceptions::{PyTypeError, PyValueError};
        let Some(receipt) = child(row, "receipt")? else {
            return Ok(false);
        };
        if dict_field!(row, "state").ne("completed")? {
            return Ok(false);
        }
        let py = row.py();
        let action = PyDict::new(py);
        for key in ["tool_id", "action", "params"] {
            action.set_item(key, row.as_any().field(key)?)?;
        }
        let invalid =
            |e: &PyErr| e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py);
        let fingerprint = match digest.call1((action,)) {
            Err(e) if invalid(&e) => return Ok(false),
            other => other?,
        };
        if !dict_field!(row, "fingerprint").eq(fingerprint)?
            || receipt_agreement(row, &receipt, true, Some(steps.as_any()))?
                .is_none_or(|v| v.string() != Some("completed"))
            || !scan_error(python_rows(&receipt, steps, false))?.is_empty()
        {
            return Ok(false);
        }
        let report = dict_field!(&receipt, "verification");
        if read
            && dict_field!(row, "tool_id").ne("desktop_automation")?
            && flag(row, "read_only", true)?
        {
            return business_completion(&report);
        }
        let verified = flag(&receipt, "verified", true)?;
        Ok(verified && navigation.call1((row,))?.is_truthy()?
            || business_completion(&report)?
                && (verified
                    || peers.is_truthy()? && prerequisite.call1((row, peers))?.is_truthy()?))
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        super::control::register(m)?;
        requests::host::register(m)?;
        trace::register(m)?;
        m.add_class::<ObservationTurn>()?;
        native_functions!(m;
            control_conflict, control_stops_execution, control_phase, control_result,
            matches_control, control_request, restore_cancellation, restart_allowed,
            continuation_requires_history, rewind_continuation, safe_retry_error,
            request_run_control, control_rebase, project_continuation, project_run_resume,
        )?;

        native_functions!(m; cancellation_cursor, valid_identity)?;
        m.add("LIFECYCLE_PROTOCOL", PROTOCOL)?;
        m.add(
            "MODEL_TERMINAL_STATES",
            pyo3::types::PyFrozenSet::new(m.py(), MODEL_TERMINAL_STATES)?,
        )?;
        m.add(
            "LIFECYCLE_METHODS",
            pyo3::types::PyFrozenSet::new(m.py(), METHODS)?,
        )?;
        native_functions!(m;
            admit_lifecycle_attempt, lifecycle_refusal, lifecycle_summary, lifecycle_fact,
            validate_lifecycle_fact, receipt_transition, project_native_receipt, receipt_completion,
        )
    }
}

/// A terminal provider observation is final. A later accounting receipt may
/// complete its ledger, but it cannot describe another execution.
#[derive(Debug, PartialEq)]
pub enum Observation {
    Keep,
    VerifySettlement,
    Advance,
}

pub const MODEL_TERMINAL_STATES: [&str; 3] = ["completed", "failed", "cancelled"];

pub(crate) fn terminal_model_state(s: &str) -> bool {
    MODEL_TERMINAL_STATES.contains(&s)
}

pub fn model_observation(before: &str, after: &str) -> Observation {
    use terminal_model_state as terminal;
    match (before, after) {
        (a, b) if terminal(a) && terminal(b) => Observation::VerifySettlement,
        (a, _) if terminal(a) => Observation::Keep,
        ("unknown", b) if !terminal(b) => Observation::Keep,
        ("running", "pending") => Observation::Keep,
        _ => Observation::Advance,
    }
}

#[test]
fn durable_model_calls_do_not_reopen() {
    use Observation::*;
    for state in ["completed", "failed", "cancelled"] {
        assert_eq!(model_observation(state, "pending"), Keep);
        assert_eq!(model_observation(state, "completed"), VerifySettlement);
        assert_eq!(model_observation("unknown", state), Advance);
    }
    assert_eq!(model_observation("unknown", "running"), Keep);
    assert_eq!(model_observation("running", "pending"), Keep);
}
