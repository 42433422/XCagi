//! Like Codex thread_history_projection::project_rollout_line, project only
//! persisted units. File receipts are already scoped by the caller. A paused
//! or waiting task keeps its public stage even when a receipt is newer.
use crate::{context::View, dispatch::progress_summary, verification::Row};
use pyo3::{
    intern,
    prelude::*,
    types::{PyDict, PyList},
};

type Value<'py> = Bound<'py, PyAny>;
type Units<'py> = Bound<'py, PyList>;

fn counts<'py>(
    rows: &Units<'py>,
    files: bool,
    finished: bool,
) -> PyResult<(Row<'py>, usize, usize)> {
    let key = intern!(rows.py(), "status");
    let mut states = Vec::with_capacity(rows.len());
    for row in rows {
        let state = if files {
            row.get_item(key)?
        } else {
            row.getattr(key)?
        };
        // Legacy scalar states contribute no credit. Containers are invalid.
        if !state.is_string() {
            state.hash()?;
        }
        states.push(state.string().unwrap_or_default().to_owned());
    }
    let (done, settled, current, percent) = progress_summary(states, files, finished);
    let out = PyDict::new(rows.py());
    out.set_item("percent", percent)?;
    out.set_item("completed_units", done)?;
    out.set_item("settled_units", settled)?;
    out.set_item("total_units", rows.len())?;
    out.set_item("current_unit", current)?;
    Ok((out, done, current))
}

fn stage(status: &str) -> &'static str {
    match status {
        "queued" => "排队中",
        "planning" => "正在生成执行计划",
        "running" => "执行中",
        "retrying" => "正在重试",
        "waiting_user" => "等待处理",
        "waiting_auth" => "等待授权",
        "waiting_input" => "等待补充信息",
        "waiting_approval" => "等待审批",
        "paused" => "已暂停，可继续",
        "blocked" => "任务已阻塞，请核对原因",
        "completed" => "任务完成",
        "failed" => "执行失败",
        "cancelled" => "已取消",
        _ => "状态待同步",
    }
}

fn file_stage(value: &Value<'_>) -> Option<&'static str> {
    Some(match value.string()? {
        "pending" => "未开始",
        "queued" => "等待预演",
        "parsing" => "正在解析文件",
        "previewing" => "正在生成预演",
        "loading" => "正在保存源数据",
        "transforming" => "正在校验数据",
        "preview_ready" => "预演完成，等待入库",
        "executing" => "正在执行导入",
        "persisting" => "正在写入业务数据",
        "completed" => "文件已完成",
        "interrupted" => "预演待继续",
        "partial" => "部分数据已写入",
        "failed" => "处理失败",
        "unknown" => "写入结果待核对",
        "unverified" => "没有可核对的回执",
        _ => return None,
    })
}

#[pyfunction]
pub(super) fn file_progress<'py>(
    files: &Units<'py>,
    status: &Value<'py>,
    legacy: bool,
    continued: bool,
    updated_at: &Value<'py>,
) -> PyResult<Row<'py>> {
    let py = files.py();
    let (out, done, index) = counts(files, true, status.eq("completed")?)?;
    let current = files.get_item(index.saturating_sub(1))?;
    let mut written = 0_i32.into_pyobject(py)?.into_any();
    for file in files {
        written = written.add(file.get_item(intern!(py, "executed_rows"))?)?;
    }
    let template = if legacy {
        "{1}/{2} 份已完成 · 已确认写入 {3} 行"
    } else if continued {
        "{0} · {1}/{2} 份已完成 · 已确认写入 {3} 行"
    } else {
        "{0} · {1}/{2} 份已完成"
    };
    let args = (current.get_item("name")?, done, files.len(), &written);
    let detail = template.into_pyobject(py)?.call_method1("format", args)?;
    out.set_item("basis", "files")?;
    out.set_item("indeterminate", false)?;
    out.set_item("detail", detail)?;
    out.set_item("executed_rows", written)?;
    out.set_item("files", files)?;
    out.set_item("updated_at", updated_at)?;
    if status.eq("running")? {
        let label =
            file_stage(&current.get_item("stage")?).or(file_stage(&current.get_item("status")?));
        out.set_item("stage", label.unwrap_or("执行中"))?;
    } else if legacy {
        out.set_item("stage", "结果待核对")?;
    }
    Ok(out)
}

fn step_label<'py>(step: &Value<'py>) -> PyResult<Value<'py>> {
    let py = step.py();
    let mut label = step.getattr(intern!(py, "description"))?;
    if !label.is_truthy()? {
        let ids = (step.getattr("tool_id")?, step.getattr("action")?);
        label = intern!(py, "{}.{}").call_method1("format", ids)?;
    }
    label.str()?.call_method0(intern!(py, "strip"))
}

type Display<'py> = (Value<'py>, Value<'py>, Value<'py>, Value<'py>, Value<'py>);

#[pyfunction]
pub(super) fn task_progress<'py>(
    status: &Value<'py>,
    steps: &Units<'py>,
    attempt: &Value<'py>,
    updated_at: &Value<'py>,
    context: Display<'py>,
    files: &Row<'py>,
) -> PyResult<Row<'py>> {
    let (state, wait, action, blocked, mut detail) = context;
    let finished = status.eq("completed")?;
    let (out, _, index) = counts(steps, false, finished)?;
    let control = action.string();
    let label = match (control, blocked.string()) {
        (Some("pause"), _) => "正在请求暂停",
        (Some("cancel"), _) => "正在请求取消",
        (_, Some("unknown")) => "结果待核对",
        (_, Some("runtime_setup")) => "运行准备受阻，请核对模型与服务配置",
        _ => stage(state.string().unwrap_or_default()),
    };
    if index > 0 {
        let text = step_label(&steps.get_item(index - 1)?)?;
        if text.is_truthy()? {
            detail = text;
        }
    }
    out.set_item("stage", label)?;
    out.set_item("detail", detail)?;
    out.set_item("status", status)?;
    out.set_item("attempt", attempt)?;
    out.set_item("indeterminate", steps.is_empty() && !finished)?;
    out.set_item("basis", if steps.is_empty() { "status" } else { "steps" })?;
    out.set_item("updated_at", updated_at)?;
    if wait.is_truthy()? {
        out.set_item("wait_reason", &wait)?;
    }
    if !files.is_empty() {
        out.update(files.as_mapping())?;
        if matches!(control, Some("pause" | "cancel")) || wait.is_truthy()? {
            out.set_item("stage", label)?;
        }
    }
    Ok(out)
}
