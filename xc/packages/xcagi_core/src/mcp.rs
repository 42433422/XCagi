//! Static MCP envelopes for Codex tools/src/mcp_tool.rs. The host supplies live contracts.
use crate::schema::object;
#[cfg(feature = "python")]
use pyo3::prelude::*;
use serde_json::{json, Value};

fn tool(description: &str, required: Option<&[&str]>, fields: Value) -> Value {
    // Preserve MCP property order and distinguish absent required from an empty list.
    let mut schema = object(&[], fields);
    if let Value::Object(map) = &mut schema {
        map.shift_remove("required");
    }
    if let Some(keys) = required {
        schema["required"] = json!(keys);
    }
    schema["additionalProperties"] = json!(false);
    json!({"description":description,"inputSchema":schema})
}

pub fn catalog() -> Value {
    let call = json!({"type":"string","minLength":1,"maxLength":160});
    let node = json!({"type":"string","minLength":1,"maxLength":80});
    let digest = json!({"type":"string","pattern":"^[a-f0-9]{64}$"});
    let nonempty = json!({"type":"string","minLength":1});
    json!({
        "capability_search": tool(r#"优先使用 execute_read 已列出的只读契约。缺少所需能力时才检索，返回完整契约和 schema_digest，可直接提交 execute_action；桌面页面仅供导航。query 留空可分页浏览。"#,
            Some(&[]), json!({"query": "string",
                "limit": {"type":"integer","minimum":1,"maximum":30},
                "offset": {"type":"integer","minimum":0}})),
        "capability_describe": tool(r#"按需重新读取已知能力的最新完整契约；capability_search 已返回完整契约时无需调用。入参分字段：员工委派用 tool_id="employee", action="execute"（不要整体塞进一个字段）。静态工具枚举不代表当前账号权限，不要猜测配对或循环重试。"#,
            Some(&["tool_id","action"]), json!({"tool_id": "string", "action": "string"})),
        "execute_action": tool(r#"使用本轮已暴露或 capability_search 返回的完整契约提交企业动作；宿主绑定契约并生成调用标识。待审批或未知结果不是完成，不可更换调用标识重复提交。委派员工包：{"tool_id":"employee","action":"execute","params":{"employee_id":"员工包ID","task":"具体任务"}}。"#,
            Some(&["tool_id","action","params"]), json!({"tool_id": "string",
                "action": "string",
                "call_id": "string",
                "goal_node_id": node,
                "schema_digest": digest,
                "params": "object"})),
        "execute_read": tool(r#"按本轮授权读取。tool_id 只填工具名，动作单独填入 action。宿主生成调用标识和摘要，刷新同一事实时才传新 call_id。"#,
            Some(&["tool_id","action","params"]), json!({"tool_id": nonempty,
                "action": nonempty,
                "params": "object",
                "call_id": call,
                "goal_node_id": node})),
        "task_evidence": tool(r#"读取本次运行已提交动作的真实任务状态和证据。"#,
            Some(&["call_id"]), json!({"call_id": "string"})),
        "request_input": tool(r#"仅当缺失信息确实阻断当前交付或业务操作缺关键参数时登记问题并等待；可在对话内完成的草案和修订应先直接交付，不得为对话内修订索要任务或目标内部 ID。提问不等于任务完成，也不构成审批或执行授权。"#,
            Some(&["question"]), json!({"question": "string"})),
        "task_recovery_context": tool(r#"读取原子任务的局部失败、影响范围、已核验成果、剩余目标和严格计划修订合同。"#,
            Some(&["call_id"]), json!({"call_id": call})),
        "propose_task_strategies": tool(r#"在原任务登记并预审多个替代策略，不执行业务。先读取 task_recovery_context 的strategies.batch_schema 和 context_digest；保留失败候选与证据后由原线程比较。"#,
            Some(&["call_id","batch"]), json!({"call_id": call, "batch": "object"})),
        "evaluate_task_plans": tool(r#"独立评估原 propose_task_strategies 已登记候选的同一 ID、修订和 schema。使用登记回执 selection_context_digest；缺失或失效时重新读取 task_recovery_context.selection；模型不得指定宿主权重或赢家。只读预演不执行业务动作，返回 selection_id 不代表已执行。"#,
            Some(&["call_id","candidate_set"]), json!({"call_id": call, "candidate_set": "object"})),
        "revise_task_plan": tool(r#"在原任务上提交局部替代子图。必须先读取 task_recovery_context 和当前能力契约；未知副作用须先对账，权限、审批、预算和目标保持原约束。提交成功不代表业务完成。"#,
            Some(&["call_id","attempt_id"]), json!({"call_id": call,
                "attempt_id": call,
                "selection_id": digest,
                "strategy_candidate_id": node,
                "selection_reason": {"type":"string","minLength":1,"maxLength":4000},
                "revision": "object",
                "schema_digests": {"type":"object","additionalProperties":digest}})),
        "assess_task": {"description": r#"用当前SDK推理提交原任务十二维复杂度及策略评估，不执行业务、不扩张目标或权限。先传 {} 读取观察，再同时传 assessment、expected_revision、observation_digest。constraints 每项仅填 source_id、source_excerpt、text。当前请求的 source_id 用 request。所有 evidence（含 persistent_goal）用字符串数组，如 ["用户原话"]。collaboration.benefit 和 cost 填非负数字，说明写入 reason。"#},
        "task_plan_read": tool(r#"读取原 SQL 任务的层级目标、计划版本、可执行叶节点、剩余资源和原回执。简单任务无需建树；规划成功不等于业务完成。"#,
            None, json!({"node_id": node,
                "offset": {"type":"integer","minimum":0},
                "limit": {"type":"integer","minimum":1,"maximum":32}})),
        "task_plan_revise": {"description": r#"提交模型自主选择的局部层级分解；expected_version 来自 task_plan_read。替换指定父目标的直接子节点，保留其他分支及已执行节点；需求 source 必须引用原始目标原文。按需递归，无最少三个任务限制。保留原失败节点；原回执证明没有业务效果时，可用 replacements 显式关联新替代节点。只提交计划，实际动作仍使用 execute_action 或 execute_read 和 goal_node_id。"#},
    })
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    #[pyfunction]
    fn mcp_schemas() -> &'static str {
        static SCHEMAS: std::sync::LazyLock<String> =
            std::sync::LazyLock::new(|| catalog().to_string());
        &SCHEMAS
    }
    m.add_function(wrap_pyfunction!(mcp_schemas, m)?)
}
