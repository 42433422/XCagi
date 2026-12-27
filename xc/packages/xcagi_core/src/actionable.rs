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

#[test]
fn uncertain_effect_wins_over_retry_and_detail() {
    let (stage, reason, action, retry) = actionable_policy("model_timeout", true, true);
    assert_eq!((stage, action, retry), ("tool", "open_task", false));
    assert!(!reason.is_empty());
    assert!(actionable_policy("model_timeout", false, false).3);
}
