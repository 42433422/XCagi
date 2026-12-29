//! Codex ErrorInfo describes the provider error. Only host-authored guidance
//! is public. An uncertain write always takes precedence over retry advice.
#[cfg(feature = "python")]
use pyo3::prelude::*;

type Advice = (&'static str, &'static str, &'static str, bool);

#[cfg_attr(feature = "python", pyfunction)]
pub fn actionable_policy(code: &str, uncertain: bool, host_detail: bool) -> Advice {
    if uncertain {
        return (
            "tool",
            "通信中断，暂无法确认上一步是否已执行，请先打开原任务核对回执",
            "open_task",
            false,
        );
    }
    if host_detail {
        return (
            if code.starts_with("react_") {
                "verify"
            } else {
                ""
            },
            "",
            "open_task",
            false,
        );
    }
    lookup(code)
}

// One row per public error code, with stage, message, next action and retryability.
#[rustfmt::skip]
fn lookup(code:&str)->Advice {
    match code {
        "xiaox_timeout" => ("runtime", "任务执行超过原定时限已安全中断，已保留已完成回执", "open_task", false),
        "runtime_component_unavailable" => ("runtime", "运行组件加载失败，请核对当前桌面服务版本", "check_version", false),
        "runtime_event_conflict" => ("runtime", "任务事件序列与持久化记录不一致，已拒绝覆盖并保留原任务", "open_task", false),
        "reconciliation_required" => ("tool", "上一步执行结果暂未确认，已停止自动重发，请先核对原任务回执", "open_task", false),
        "cancelled" => ("runtime", "任务已按请求取消，已完成部分保留原回执", "open_task", false),
        "paused" => ("runtime", "任务已暂停，可从原任务继续", "open_task", false),
        "run_inactive" => ("runtime", "原任务当前不在可续跑状态，请先查看原任务进度", "open_task", false),
        "request_conflict" => ("runtime", "请求标识与原任务不一致，已拒绝写入以防止误覆盖", "open_task", false),
        "hierarchy_invalid" => ("verify", "原任务层级证据无法核对，暂不宣称完成", "open_task", false),
        "goal_verification_budget_exhausted" => ("budget", "原任务剩余核验预算不足，无法继续自动复检", "narrow_request", false),
        "goal_verification_invalid_gap" => ("verify", "原核验缺口尚未满足自动补偿条件，请查看原任务核对缺口", "open_task", false),
        "verification_budget_insufficient" => ("budget", "原任务预算不足以同时覆盖执行与独立核验", "narrow_request", false),
        "model_rate_limited" => ("model", "当前模型服务限流，请稍后重试或切换同账号备用模型", "wait_and_retry", true),
        "model_timeout" => ("model", "模型响应超时，已保留原请求键，请勿盲目重复提交写入", "retry", true),
        "model_unavailable" => ("model", "当前所选模型暂不可用，请稍后重试或切换同账号可用模型", "switch_model", true),
        "model_auth_failed" => ("permission", "模型或账号登录凭据无效/已过期，请重新登录后再试", "reauth", false),
        "permission_denied" => ("permission", "当前账号没有执行该操作的授权，请联系管理员确认权限范围", "grant_permission", false),
        "unsupported_data_source" => ("routing", "当前系统未接入该数据源，无法直接查询", "narrow_request", false),
        "tool_rate_limited" => ("tool", "目标工具请求过于频繁，请稍后重试", "wait_and_retry", true),
        "tool_concurrency_limited" => ("tool", "目标工具并发已满，请稍后重试", "wait_and_retry", true),
        "tool_admission_timeout" => ("tool", "等待工具执行许可超时，请稍后重试", "retry", true),
        _ if code.starts_with("goal_verification_") || code.starts_with("verification_") =>
            ("verify", "独立核验未通过或条件不足，已保留原任务回执，请打开原任务查看缺口", "open_task", false),
        _ if code.starts_with("model_") =>
            ("model", "模型调用未完成，请稍后重试或切换同账号其他可用模型", "switch_model", false),
        _ if code.starts_with("auth_") || code.starts_with("permission_") =>
            ("permission", "当前登录状态或授权不足以完成该操作，请核对账号权限", "grant_permission", false),
        _ => ("", "", "open_task", false),
    }
}

// Only host messages may replace generic chat text. An incomplete review
// cannot be explained by unrelated tool errors or provider prose.
#[cfg_attr(feature = "python", pyfunction)]
pub fn execution_message(
    text: &str,
    incomplete: bool,
    stage: &str,
    codes: (&str, &str, &str),
) -> Option<String> {
    let (code, kind, exit) = codes;
    if incomplete {
        if stage != "goal_verification" || exit != "goal_verification_required" {
            return None;
        }
        return review_message(kind).map(|s| format!("{s}请在原任务中核对，勿重复提交。"));
    }
    if !matches!(
        text,
        "Agent run 失败"
            | "Agent 执行失败，详细信息已记录"
            | "agent_run_internal_error"
            | "业务任务已被安全校验阻止，未确认执行完成"
            | "业务任务执行失败，详细信息已记录"
            | "本轮执行未完成"
            | "本轮未返回可交付的回复"
            | "本轮结果未通过核验，未发布正文"
            | "本轮运行尚未完成，未确认任务完成"
    ) {
        return None;
    }
    [code, kind, exit]
        .into_iter()
        .find_map(chat_message)
        .map(str::to_owned)
}

#[rustfmt::skip]
fn review_message(code:&str) -> Option<&'static str> {
    Some(match code {
        "goal_verification_timeout" => "目标核验超时，尚不能确认任务完成。",
        "goal_verification_unavailable" => "目标核验服务暂时不可用，尚不能确认任务完成。",
        "goal_verification_format_invalid" => "目标核验结果格式无效，尚不能确认任务完成。",
        "goal_verification_transport_error" => "目标核验服务连接失败，尚不能确认任务完成。",
        "goal_verification_budget_exhausted" => "目标核验预算已用尽，尚不能确认任务完成。",
        "goal_verification_context_exhausted" => "目标核验内容超过上下文容量，尚不能确认任务完成。",
        _=>return None,
    })
}

/// None alone allows a bounded host-authored detail. Unknown codes stay private.
#[cfg_attr(feature = "python", pyfunction)]
#[rustfmt::skip]
pub fn step_guidance(code: &str, stock_out: bool, allow_detail: bool) -> Option<&'static str> {
    Some(match code {
        "unresolved_param_reference" | "tool_permission_denied" | "employee_host_admin_required"
        | "ELT_NOT_FOUND" | "ELT_SCHEMA_OUTDATED" | "elt_file_path_required"
        | "elt_preview_not_ready" | "elt_companion_incomplete" | "elt_execute_batch_incomplete"
        | "elt_center_disabled" | "tool_worker_exited" if allow_detail => return None,
        "inventory_insufficient_stock" if stock_out => "库存不足或无库存记录，请前往「库存管理 → 入库」为该产品办理入库后重试。",
        "inventory_warehouse_missing" if stock_out => "当前企业没有可用仓库，请先在「库存管理」点击「初始化默认仓库」，再为产品入库后重试。",
        "tool_admission_timeout" | "tool_circuit_open" | "tool_timeout_unknown"
        | "tool_cancelled" | "schema_validation_failed" | "preview_required" | "budget_exceeded" => chat_message(code).unwrap_or_default(),
        "execution_mode_plan_blocked" => "当前会话处于方案（只读）模式，尚未执行写入操作。如需继续执行，请明确发出「开始执行」指令或点击执行操作。",
        "tool_rate_limited" => "该工具调用过于频繁，本次操作尚未开始，请稍候片刻后重试。",
        "tool_rate_limit_backend_unavailable" => "工具限流服务暂不可用，本次操作未执行，请稍后重试。",
        "tool_concurrency_limited" => "当前并发任务已达上限，本次操作尚未开始，请稍候片刻后重试。",
        "tool_unavailable" => "目标工具服务暂时不可用，请稍后重试；若持续失败，请检查对应服务或插件状态。",
        "tool_deadline_expired" => "本次调用已超出时间预算，未继续执行。请缩小单次任务范围或稍后重试。",
        "tool_execution_interrupted" => "工具执行中途中断，结果尚未确认。请先核对原任务回执，勿重复提交。",
        "tool_worker_incomplete" => "工具执行进程异常结束，未返回完整结果。请先核对原任务状态后再决定是否重试。",
        "schema_changed" => "工具接口定义已更新，原参数已失效。请重新发起任务或刷新后再试。",
        "tool_entry_unsupported" => "当前运行环境不支持该工具入口，请检查对应模块是否已安装并启用。",
        "unknown_tool_action" => "未找到对应的工具动作，请确认相关模块已安装并处于启用状态。",
        "mutation_blocked" => "当前环境或策略不允许执行该写入操作，操作已安全拦截。",
        "PRODUCTS_REQUIRED" => "缺少有效的产品明细信息，请补充产品名称、数量或规格后重试。",
        "employee_gate_denied" => "当前员工岗位未获授权执行该工具动作，请联系管理员检查员工权限配置。",
        "mod_authorization_invalid" => "当前账号或租户对对应扩展模块的授权无效或已失效，请检查模块订阅与权限。",
        "invalid_tenant_context" => "当前租户或工作空间上下文无效，请切换正确的工作空间或重新登录后重试。",
        "approval_scope_changed" => "审批内容或上下文已发生变化，原审批凭据已失效，请重新发起审批。",
        "result_verification_required" => "操作结果尚未通过独立核验，请先查看原任务与业务记录确认后再继续。",
        "customer_deleted" => "目标客户不存在或已被删除，无法继续写入关联记录。",
        "stale_observation" => "依赖的上下文快照已过期，请刷新后重试当前操作。",
        _ => "",
    })
}

#[rustfmt::skip]
fn chat_message(code:&str)->Option<&'static str>{
    Some(match code {
        "model_request_timeout" | "llm_timeout" => "模型请求超时，本轮未确认任务完成。",
        "model_request_failed" => "模型请求失败，本轮未确认任务完成。",
        "model_response_invalid" => "模型返回的结果不符合执行要求，本轮未确认任务完成。",
        "rate_limited" => "模型或工具服务触发限流，本轮未确认任务完成。",
        "context_window_exceeded" => "模型上下文已达到容量限制，本轮未确认任务完成。",
        "model_call_budget_exhausted" => "本轮模型调用次数已达到上限，任务尚未完成。",
        "tool_call_budget_exhausted" => "本轮工具调用次数已达到上限，任务尚未完成。",
        "runtime_budget_exhausted" => "本轮执行预算已用尽，任务尚未完成。",
        "tool_loop_detected" => "检测到工具重复调用，已停止继续执行，任务尚未完成。",
        "react_no_progress_exhausted" => "原任务没有新的已核验进展，已停止重复恢复。",
        "model_stream_interrupted" => "上游模型响应流意外中断，本轮未确认任务完成。如涉及写入，请先核对原任务回执，勿重复提交。",
        "runtime_busy" => "当前账号已有任务正在执行，请等待原任务完成后再试。",
        "tool_timeout" => "工具执行超时，本轮未确认任务完成。",
        "tool_timeout_unknown" => "工具执行超时，结果尚未确认。如涉及数据写入，请先核对原任务或业务记录，勿重复提交。",
        "tool_unavailable" => "目标工具服务暂时不可用，本轮未确认任务完成，请稍后重试或检查对应服务状态。",
        "tool_rate_limited" => "工具调用过于频繁，本次操作尚未开始，请稍候片刻后重试。",
        "tool_concurrency_limited" => "工具并发任务已达上限，本次操作尚未开始，请稍候片刻后重试。",
        "tool_admission_timeout" => "工具排队等待超时，本次操作尚未开始，请稍后重试。",
        "tool_circuit_open" => "该工具暂时处于熔断保护状态，本次操作尚未开始，请稍后再试。",
        "tool_permission_denied" => "当前账号缺少执行该工具的权限，请联系管理员核对授权。",
        "tool_worker_exited" => "工具执行进程意外退出，本轮未确认任务完成，请先核对原任务状态后再决定是否重试。",
        "tool_deadline_expired" => "本次工具调用已超出时间预算，未继续执行。请缩小单次任务范围或稍后重试。",
        "tool_cancelled" => "工具执行已被取消，未继续后续步骤。",
        "execution_mode_plan_blocked" => "当前会话处于方案（只读）模式，尚未执行写入操作。如需继续执行，请明确发出「开始执行」指令。",
        "schema_validation_failed" => "工具调用参数不符合接口格式要求，请补充或修正输入信息后重试。",
        "preview_required" => "该操作需要先完成预览确认后再执行，请先执行预览步骤。",
        "budget_exceeded" => "本轮任务已达到执行预算上限，已停止继续执行。请查看原任务进度与已完成的步骤。",
        "approval_rejected" => "审批未通过，原任务未继续执行。",
        "approval_timeout" => "审批等待已超时，原任务未继续执行。",
        "clarification_timeout" => "等待补充信息已超时，原任务已停止，请重新发起或在原任务继续。",
        "goal_verification_required" => "原任务目标尚未全部通过核验，不能确认任务完成。",
        "empty_reply" => "模型没有返回可交付的正文，本轮回复未完成。",
        "agent_run_internal_error" => "Agent 执行出现内部异常，本轮未确认任务完成。",
        _ if code.starts_with("xiaox_") => return crate::admission::NATIVE_FAILURES.iter().find(|e|e.2==code).map(|e|e.3),
        _=>return review_message(code),
    })
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn gateway_message(
    stage: &str,
    kind: &str,
    reconciling: bool,
    not_started: bool,
) -> Option<String> {
    let label = match stage {
        "runtime_storage" => "读取任务存储时",
        "runtime_setup" => "检查运行配置时",
        "runtime_admission" => "受理任务时",
        "runtime_startup" => "启动运行服务时",
        "runtime_execution" => "任务执行阶段",
        "runtime_persistence" => "保存任务回执时",
        _ => return None,
    };
    let reason = match kind {
        "transient" => "服务暂时不可用",
        "database_pool_timeout" => "数据库连接池等待超时",
        "permission" => "访问被拒绝",
        "business" => "请求数据或参数校验未通过",
        "permanent" => "服务返回不可恢复错误",
        _ => "服务异常",
    };
    let guidance = if reconciling {
        "本次执行结果尚需核对，请勿重复提交业务操作。"
    } else if not_started {
        "本轮未开始执行，请检查运行服务后核对原任务。"
    } else {
        "请先核对任务状态和回执，勿重复提交。"
    };
    Some(format!("{label}，{reason}。{guidance}"))
}

#[test]
fn uncertain_effect_wins_over_retry_and_detail() {
    let (stage, reason, action, retry) = actionable_policy("model_timeout", true, true);
    assert_eq!((stage, action, retry), ("tool", "open_task", false));
    assert!(!reason.is_empty());
    assert!(actionable_policy("model_timeout", false, false).3);
}
