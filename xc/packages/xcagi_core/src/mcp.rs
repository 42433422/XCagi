//! Static MCP envelopes for Codex tools/src/mcp_tool.rs. The host supplies live contracts.
use crate::schema::object;
#[cfg(feature = "python")]
use pyo3::prelude::*;
use serde::Serialize;
use serde_json::value::RawValue;
use serde_json::{json, Value};

fn tool(description: &str, required: Option<&[&str]>, fields: Value) -> Value {
    json!({"description":description,"inputSchema":input(required,fields,true)})
}

fn input(required: Option<&[&str]>, fields: Value, closed: bool) -> Value {
    // Preserve MCP property order and distinguish absent required from an empty list.
    let mut schema = object(&[], fields);
    if let Value::Object(map) = &mut schema {
        map.shift_remove("required");
    }
    if let Some(keys) = required {
        schema["required"] = json!(keys);
    }
    if closed {
        schema["additionalProperties"] = json!(false);
    }
    schema
}

// The regular MCP catalog is also the ordered allowlist for the scoped bridge.
// Live business actions and the separate screen catalog cannot add entries.
pub(crate) static BRIDGE: std::sync::LazyLock<Value> = std::sync::LazyLock::new(catalog);

pub fn catalog() -> Value {
    let call = json!({"type":"string","minLength":1,"maxLength":160});
    let node = json!({"type":"string","minLength":1,"maxLength":80});
    let digest = json!({"type":"string","pattern":"^[a-f0-9]{64}$"});
    let nonempty = json!({"type":"string","minLength":1});
    let mut evidence = tool(
        "读取本次运行原调用的状态与证据。传 call_id，或用 call_ids 汇总多个员工委派。只核对所选调用，不替代总目标验收。",
        None,
        json!({"call_id": "string", "call_ids": {
            "type":"array","items":call,"minItems":1,"maxItems":32,"uniqueItems":true
        }}),
    );
    evidence["inputSchema"]["minProperties"] = json!(1);
    evidence["inputSchema"]["maxProperties"] = json!(1);
    json!({
        "assess_task": {"description": r#"用当前SDK推理提交原任务十二维复杂度及策略评估，不执行业务、不扩张目标或权限。先传 {} 读取观察，再同时传 assessment、expected_revision、observation_digest。constraints 每项仅填 source_id、source_excerpt、text。当前请求的 source_id 用 request。所有 evidence（含 persistent_goal）用字符串数组，如 ["用户原话"]。collaboration.benefit 和 cost 填非负数字，说明写入 reason。"#},
        "capability_search": tool(r#"优先使用 execute_read 已列出的只读契约。缺少所需能力时才检索，返回完整契约和 schema_digest，可直接提交 execute_action；桌面页面仅供导航。找员工时传 employees_only=true，按岗位或姓名查询，query 留空浏览当前账号可用员工，下一页 offset 用 employee_next_offset。"#,
            Some(&[]), json!({"query": "string", "employees_only": "boolean",
                "limit": {"type":"integer","minimum":1,"maximum":30},
                "offset": {"type":"integer","minimum":0}})),
        "capability_describe": tool(r#"按需重新读取已知能力的最新完整契约；capability_search 已返回完整契约时无需调用。入参分字段：员工委派用 tool_id="employee", action="execute"（不要整体塞进一个字段）。静态工具枚举不代表当前账号权限，不要猜测配对或循环重试。"#,
            Some(&["tool_id","action"]), json!({"tool_id": "string", "action": "string"})),
        "execute_action": tool(r#"使用本轮已暴露或 capability_search 返回的完整契约提交企业动作；宿主绑定契约并生成调用标识。待审批或未知结果不是完成，不可更换调用标识重复提交。委派员工包：{"tool_id":"employee","action":"execute","params":{"employee_id":"员工包ID","task":"具体任务"}}。协作时 params.input.assignments 逐项填 task_id、employee_id、objective、depends_on，独立任务不设依赖。"#,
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
        "task_evidence": evidence,
        "task_plan_read": tool(r#"读取原 SQL 任务的层级目标、计划版本、可执行叶节点、剩余资源和原回执。简单任务无需建树；规划成功不等于业务完成。"#,
            None, json!({"node_id": node,
                "offset": {"type":"integer","minimum":0},
                "limit": {"type":"integer","minimum":1,"maximum":32}})),
        "task_plan_revise": {"description": r#"提交模型自主选择的局部层级分解；expected_version 来自 task_plan_read。替换指定父目标的直接子节点，保留其他分支及已执行节点；向已有分解追加员工时传 append_employees=true，nodes 只填新的 employee.execute 原子节点，不能附带 replacements；需求 source 必须引用原始目标原文。按需递归，无最少三个任务限制。保留原失败节点；原回执证明没有业务效果时，可用 replacements 显式关联新替代节点。只提交计划，实际动作仍使用 execute_action 或 execute_read 和 goal_node_id。"#},
        "task_recovery_context": tool(r#"读取原子任务的局部失败、影响范围、已核验成果、剩余目标和严格计划修订合同。"#,
            Some(&["call_id"]), json!({"call_id": call})),
        "evaluate_task_plans": tool(r#"独立评估原 propose_task_strategies 已登记候选的同一 ID、修订和 schema。使用登记回执 selection_context_digest；缺失或失效时重新读取 task_recovery_context.selection；模型不得指定宿主权重或赢家。只读预演不执行业务动作，返回 selection_id 不代表已执行。"#,
            Some(&["call_id","candidate_set"]), json!({"call_id": call, "candidate_set": "object"})),
        "propose_task_strategies": tool(r#"在原任务登记并预审多个替代策略，不执行业务。先读取 task_recovery_context 的strategies.batch_schema 和 context_digest；保留失败候选与证据后由原线程比较。"#,
            Some(&["call_id","batch"]), json!({"call_id": call, "batch": "object"})),
        "revise_task_plan": tool(r#"在原任务上提交局部替代子图。必须先读取 task_recovery_context 和当前能力契约；未知副作用须先对账，权限、审批、预算和目标保持原约束。提交成功不代表业务完成。"#,
            Some(&["call_id","attempt_id"]), json!({"call_id": call,
                "attempt_id": call,
                "selection_id": digest,
                "strategy_candidate_id": node,
                "selection_reason": {"type":"string","minLength":1,"maxLength":4000},
                "revision": "object",
                "schema_digests": {"type":"object","additionalProperties":digest}})),
        "request_input": tool(r#"仅当缺失信息确实阻断当前交付或业务操作缺关键参数时登记问题并等待；可在对话内完成的草案和修订应先直接交付，不得为对话内修订索要任务或目标内部 ID。提问不等于任务完成，也不构成审批或执行授权。"#,
            Some(&["question"]), json!({"question": "string"})),
    })
}

// The catalog fixes the screen action's class alongside its input. Adding
// a general MCP tool never implicitly opts it into screen control.
enum Access {
    General,
    Read,
    Write,
}

// Codex tools/src/mcp_tool.rs bounds the schema before exposing a function.
// Local references belong to their original root. Keep those searchable only.
#[cfg_attr(feature = "python", pyfunction)]
pub fn inline_schema(encoded: &str) -> bool {
    encoded.len() <= 8000
        && ![
            r#""$ref""#,
            r#""$dynamicRef""#,
            r#""$id""#,
            r#""$anchor""#,
            r#""$dynamicAnchor""#,
        ]
        .iter()
        .any(|token| encoded.contains(token))
}

pub const WORD_DRAFT_HINT: &str = r#"生成 Word 报告用 generate_office_document.execute。经营分析先用 execute_read 查授权的市场和交付总览，区分快照与当日增量。直接把写好的正文按此结构传入 params，首次用 {"output_format":"docx","draft_publication":{"title":"报告标题","paragraphs":["完整正文第一段","第二段"],"previous_version":null}}。不传 prompt、request、文件名或路径，不另调 assess_task。等待原审批及制品回执。"#;
pub const EXCEL_EXPORT_HINT: &str = r#"用 execute_action 提交 {"tool_id":"excel_analysis","action":"export","params":{"file_path":"示例.xlsx","rows":[{"品名":"示例","数量":1}]}}。按原请求填写文件名和数据。单次直接导出无需 assess_task，等真实回执，禁止编造下载链接或审批。"#;
pub const EMPLOYEE_DISPATCH_HINT: &str = r#"原单已指定员工和技能，无需重选。完成评估和必要计划后按原权限审批，执行时只用 {"tool_id":"employee","action":"execute","params":{"employee_call":"original"}}，已登记计划须带 goal_node_id。"#;
const DESKTOP_HINT: &str = r#"仅当任务确实需要查看桌面应用或网页界面（如当前窗口、界面操作）时才观察界面，不要用于文件读写、数据查询、账号密码或系统隐私权限设置；没有对应能力时如实说明。tool_id="desktop_automation",action="computer_observe",params={"include_controls":true}。操作仅在授权内按当前界面进行，操作后重新观察。"#;

// Serialize each authorized schema verbatim. Re-parsing as Value would round
// large integer constants and change what the published digest authorizes.
#[derive(Serialize)]
struct Action<'a> {
    r#if: Value,
    then: Then<'a>,
}
#[derive(Serialize)]
struct Then<'a> {
    properties: Parameters<'a>,
}
#[derive(Serialize)]
struct Parameters<'a> {
    params: &'a RawValue,
    schema_digest: Value,
}
#[derive(Serialize)]
struct Read<'a> {
    description: &'a str,
    required: [&'static str; 3],
    properties: ReadFields<'a>,
}
#[derive(Serialize)]
struct ReadFields<'a> {
    tool_id: Value,
    action: Value,
    params: ReadInput<'a>,
}
#[derive(Serialize)]
#[serde(untagged)]
enum ReadInput<'a> {
    Direct(&'a RawValue),
    #[serde(rename_all = "camelCase")]
    Paged {
        one_of: (DirectPage<'a>, Value),
    },
}
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct DirectPage<'a> {
    all_of: (&'a RawValue, Value),
}

pub const INLINE_LIMIT: usize = 8;
// Tool, action, description, digest, source schema, host read permission and batch count.
type Offer = (String, String, String, String, String, bool, usize);
pub fn task_projection(offers: Vec<Offer>, office: (String, String)) -> Result<String, String> {
    if offers.len() > INLINE_LIMIT || offers.iter().any(|row| !inline_schema(&row.4)) {
        return Err("invalid inline MCP projection".into());
    }
    let mut actions = Vec::new();
    let mut reads = Vec::new();
    let mut labels = Vec::new();
    let mut hints = [false; 3];
    for (tool, action, description, digest, encoded, read, pages) in &offers {
        let schema: &RawValue = serde_json::from_str(encoded).map_err(|err| err.to_string())?;
        let short = |limit| {
            &description[..description
                .char_indices()
                .nth(limit)
                .map_or(description.len(), |(index, _)| index)]
        };
        let id = json!({"const":tool});
        let op = json!({"const":action});
        actions.push(Action{
            r#if:json!({"required":["tool_id","action"],"properties":{"tool_id":id,"action":op}}),
            then:Then{properties:Parameters{params:schema,schema_digest:json!({
                "type":"string","description":format!("{} 当前契约摘要：{digest}",short(300))
            })}}
        });
        hints[0] |= tool == &office.0 && action == &office.1;
        hints[1] |= tool == "excel_analysis" && action == "export";
        hints[2] |= tool == "desktop_automation" && action == "computer_observe";
        if !read {
            continue;
        }
        let params = if *pages == 0 {
            ReadInput::Direct(schema)
        } else {
            ReadInput::Paged {
                one_of: (
                    DirectPage {
                        all_of: (schema, json!({"not":{"required":["original_batch"]}})),
                    },
                    json!({"type":"object","required":["original_batch"],"additionalProperties":false,
                       "properties":{"original_batch":{"type":"integer","minimum":1,"maximum":pages,
                       "description":"原名单每 100 项一批，按原顺序从 1 开始"}}}),
                ),
            }
        };
        reads.push(Read {
            description: short(300),
            required: ["tool_id", "action", "params"],
            properties: ReadFields {
                tool_id: id,
                action: op,
                params,
            },
        });
        labels.push(format!("tool_id={tool}, action={action}（{}）", short(100)));
    }
    let mut suffix = String::new();
    for (show, hint) in hints
        .into_iter()
        .zip([WORD_DRAFT_HINT, EXCEL_EXPORT_HINT, DESKTOP_HINT])
    {
        if show {
            suffix.push(' ');
            suffix.push_str(hint);
        }
    }
    let read_suffix = format!(" 当前可直接读取：{}", labels.join("、"));
    serde_json::to_string(&(actions, suffix, reads, read_suffix)).map_err(|err| err.to_string())
}

pub struct ScreenCatalog {
    pub tools: String,
    pub reads: Vec<&'static str>,
    writes: Vec<&'static str>,
}

pub static SCREEN: std::sync::LazyLock<ScreenCatalog> = std::sync::LazyLock::new(|| {
    use Access::*;
    let (mut reads, mut writes) = (Vec::new(), Vec::new());
    let mut spec = |access,
                    name: &'static str,
                    description: &str,
                    required: Option<&[&str]>,
                    closed,
                    fields| {
        match access {
            Read => reads.push(name),
            Write => writes.push(name),
            General => {}
        }
        json!({"name":name,"description":description,"inputSchema":input(required,fields,closed)})
    };
    let upload = json!({"type":"array","items":{
        "type":"object","properties":{
            "name":{"type":"string"},
            "url":{"type":"string","description":"同源 /api/agent/runs/{run_id}/artifacts/{artifact_id}，不接受查询或片段"},
            "base64":{"type":"string","description":"文件内容的 base64"},
            "text":{"type":"string","description":"纯文本内容"},
            "type":{"type":"string","description":"MIME 类型"}
        },"required":["name"]}});
    let tools = json!([
        spec(General, "api_catalog", "查询当前账号真正可用的能力、工具与员工，读取唯一 ToolSpec 能力目录。",
            None, true, json!({})),
        spec(General, "knowledge_search", "在 AIOPEN 系统地图中检索业务能力：按关键字返回匹配的 operation、风险等级、scope 与使用时机。替代一次性拉取全量目录。",
            Some(&["query"]), false, json!({
            "query": {"type": "string","description": "自然语言或关键字，如「创建订单」"},
            "domain": {"type": "string","description": "可选：限定业务域，如 products / orders"},
            "limit": {"type": "integer","description": "返回条数，默认 10，最大 50"}
        })),
        spec(General, "operation_describe", "读取单个 operation 的完整语义卡片：方法、路径、风险、scope 与使用时机、副作用、示例。",
            Some(&["operation_id"]), false, json!({
            "operation_id": {"type": "string","description": "来自 knowledge_search 的 operation_id"}
        })),
        spec(General, "operation_call", "按 capability.<tool_id>.<action> 执行当前账号可用的业务能力，params 必须满足目录 input_schema。写操作需要稳定 request_id；审批、权限和幂等由原 AgentTask 执行链统一校验，等待审批或结果未知时只查询原 run_id，不要换号重发。",
            Some(&["operation_id"]), false, json!({
            "operation_id": {"type": "string","description": "来自 knowledge_search / operation_describe 的 operation_id"},
            "params": {"type": "object","description": "路径参数与查询参数，键名与 operation 卡片一致"},
            "request_id": {"type": "string","description": "写操作的稳定请求号，重试沿用原值"}
        })),
        spec(General, "chat", "向小C提交带稳定 request_id 的目标；使用当前账号能力规划，返回原任务状态、审批与核验回执。",
            Some(&["message", "request_id"]), false, json!({
            "message": {"type": "string","description": "要发送的消息"},
            "request_id": {"type": "string","description": "同一意图重试保持原请求号"}
        })),
        spec(General, "capability_loop", "只读闭环自检：账号能力发现 → 受控只读执行 → 原任务核验回执；不通过自检发起业务写入或付费对话。",
            None, true, json!({
            "operation_id": {"type": "string","description": "可选：当前账号可用的只读 capability ID"},
            "params": "object",
            "request_id": "string"
        })),
        spec(Read, "ui_sessions", "列出当前在线的虚拟光标 screen 会话（XCAGI 前端开启远程操控后出现）。",
            None, true, json!({})),
        spec(Read, "ui_snapshot", "采集当前页面的可访问性树快照：每个可见可交互节点分配本次快照内稳定的 ref，并给出角色、可访问名称、状态与位置；selector 仅作兼容回退。后续 ui_click / ui_type / ui_select / ui_upload / ui_verify 优先使用 ref。",
            None, false, json!({
            "session_id": {"type": "string","description": "目标会话，缺省取第一个在线会话"}
        })),
        spec(Write, "ui_navigate", "让 XCAGI 前端跳转到指定路由路径（虚拟光标会话内 router.push）。",
            Some(&["path"]), false, json!({
            "path": {"type": "string","description": "前端路由路径，如 /products"},
            "session_id": "string"
        })),
        spec(Write, "ui_click", "虚拟光标移动到指定元素并真实点击（带可视化动画）。优先使用 ui_snapshot 的 ref。",
            None, false, json!({
            "ref": {"type": "string","description": "来自 ui_snapshot 的节点 ref"},
            "selector": {"type": "string","description": "兼容回退：CSS 选择器（来自 ui_snapshot）"},
            "text": {"type": "string","description": "可选：按可见文本匹配元素（ref/selector 缺省时使用）"},
            "session_id": "string"
        })),
        spec(Write, "ui_type", "在指定输入框中输入文本（聚焦 + 写值 + 派发 input/change 事件）。优先使用 ref。",
            Some(&["text"]), false, json!({
            "ref": {"type": "string","description": "来自 ui_snapshot 的输入节点 ref"},
            "selector": {"type": "string","description": "兼容回退：输入框 CSS 选择器"},
            "text": {"type": "string","description": "要输入的文本"},
            "session_id": "string"
        })),
        spec(Write, "ui_select", "选择下拉项：原生 select 直接按 value 选中；自定义下拉先点开再按可见文本匹配 option。value/values/label 至少提供一个。",
            None, false, json!({
            "ref": {"type": "string","description": "来自 ui_snapshot 的下拉节点 ref"},
            "selector": {"type": "string","description": "兼容回退：CSS 选择器"},
            "value": {"type": "string","description": "单个选项值"},
            "values": {"type": "array","items": {"type": "string"},"description": "多选值（原生 multiple select）"},
            "label": {"type": "string","description": "自定义下拉的可见文本"},
            "session_id": "string"
        })),
        spec(Write, "ui_upload", "向文件输入框投放文件：files 每项提供 name 以及 url（同源 Agent 文件产物）或 base64/text 内容，必要时带 type。会派发 input/change 事件。",
            Some(&["files"]), false, json!({
            "ref": {"type": "string","description": "来自 ui_snapshot 的 file input ref"},
            "selector": {"type": "string","description": "兼容回退：CSS 选择器"},
            "files": upload,
            "session_id": "string"
        })),
        spec(Read, "ui_wait", "等待页面条件成立（轮询）：元素出现（ref/selector）、页面文本出现、URL 包含、或元素消失（gone_ref/gone_selector）。超时返回 success=false 并说明未满足项。",
            None, false, json!({
            "ref": {"type": "string","description": "等待该节点出现"},
            "selector": {"type": "string","description": "等待该选择器出现"},
            "text": {"type": "string","description": "等待页面可见文本出现"},
            "url_contains": {"type": "string","description": "等待 URL 包含该片段"},
            "gone_ref": {"type": "string","description": "等待该节点消失"},
            "gone_selector": {"type": "string","description": "等待该选择器消失"},
            "timeout_ms": {"type": "integer","description": "超时毫秒，默认 5000，最大 15000"},
            "session_id": "string"
        })),
        spec(Read, "ui_verify", "校验页面状态并返回逐项结论：元素存在、可见文本包含、输入值等于、URL 包含。任一失败即 success=false，便于 Agent 判断操作是否生效。",
            None, false, json!({
            "ref": {"type": "string","description": "待校验节点 ref"},
            "selector": {"type": "string","description": "待校验节点 CSS 选择器"},
            "text": {"type": "string","description": "页面可见文本应包含的内容"},
            "value": {"type": "string","description": "ref/selector 指向控件的值应等于"},
            "url_contains": {"type": "string","description": "URL 应包含的片段"},
            "session_id": "string"
        })),
        spec(Read, "ui_screenshot", "截取当前页面（或 ref/selector 指定区域）为图片，返回 data_url 与尺寸；基于 DOM 重绘，不含跨域 iframe 与视频画面。",
            None, false, json!({
            "ref": {"type": "string","description": "可选：只截取该节点"},
            "selector": {"type": "string","description": "可选：只截取该选择器"},
            "max_width": {"type": "integer","description": "最大像素宽度，默认 1280，超出会等比缩小"},
            "session_id": "string",
            "save_artifact": {"type": "boolean", "description": "任务明确要求交付文件时，在原授权任务保存私有PNG附件；须指定当前会话和区域。默认不保存。"}
        })),
        spec(Write, "ui_scroll", "滚动页面或将指定元素滚动到可见区域。优先使用 ref。",
            None, false, json!({
            "ref": {"type": "string","description": "来自 ui_snapshot 的节点 ref"},
            "selector": {"type": "string","description": "兼容回退：滚动到该元素"},
            "delta_y": {"type": "number","description": "可选：垂直滚动像素（正值向下）"},
            "session_id": "string"
        })),
    ]);
    ScreenCatalog {
        tools: tools.to_string(),
        reads,
        writes,
    }
});

pub fn screen_write(action: &str) -> bool {
    SCREEN.writes.contains(&action)
}

#[test]
fn screen_roles_are_disjoint() {
    let catalog: Value = serde_json::from_str(&SCREEN.tools).unwrap();
    assert_eq!(catalog.as_array().unwrap().len(), 17);
    assert_eq!((SCREEN.reads.len(), SCREEN.writes.len()), (5, 6));
    assert!(SCREEN.reads.iter().all(|a| !screen_write(a)));
    assert!(screen_write("ui_click") && !screen_write("operation_call"));
}

#[test]
fn screenshot_file_is_opt_in_without_new_authority() {
    let catalog: Value = serde_json::from_str(&SCREEN.tools).unwrap();
    let screenshot = catalog
        .as_array()
        .unwrap()
        .iter()
        .find(|tool| tool["name"] == "ui_screenshot")
        .unwrap();
    let input = &screenshot["inputSchema"];
    assert_eq!(input["properties"]["save_artifact"]["type"], "boolean");
    assert!(input.get("required").is_none());
    assert!(SCREEN.reads.contains(&"ui_screenshot"));
    assert!(!screen_write("ui_screenshot"));
    assert_eq!(
        catalog
            .as_array()
            .unwrap()
            .iter()
            .filter(|tool| tool["inputSchema"]["properties"]
                .get("save_artifact")
                .is_some())
            .count(),
        1
    );
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    #[pyfunction]
    fn mcp_schemas() -> &'static str {
        static SCHEMAS: std::sync::LazyLock<String> =
            std::sync::LazyLock::new(|| BRIDGE.to_string());
        &SCHEMAS
    }
    #[pyfunction(name = "task_projection")]
    fn project(offers: Vec<Offer>, office: (String, String)) -> PyResult<String> {
        task_projection(offers, office).map_err(pyo3::exceptions::PyValueError::new_err)
    }
    m.add("XIAOX_INLINE_LIMIT", INLINE_LIMIT)?;
    m.add("WORD_DRAFT_HINT", WORD_DRAFT_HINT)?;
    m.add("EXCEL_EXPORT_HINT", EXCEL_EXPORT_HINT)?;
    m.add("EMPLOYEE_DISPATCH_HINT", EMPLOYEE_DISPATCH_HINT)?;
    native_functions!(m; project, inline_schema)?;
    use pyo3::types::{PyFrozenSet, PyTuple};
    m.add(
        "XIAOX_TOOL_NAMES",
        PyTuple::new(m.py(), BRIDGE.as_object().unwrap().keys())?,
    )?;
    let output = crate::schema::object(
        &["success"],
        json!({
            "success":"boolean", "message":"string", "code":"string", "data":{},
            "routes":"array", "sessions":"array", "status_code":"integer"
        }),
    );
    m.add("AIOPEN_OUTPUT", output.to_string())?;
    m.add("AIOPEN_TOOLS", SCREEN.tools.as_str())?;
    m.add("SCREEN_READS", PyFrozenSet::new(m.py(), &SCREEN.reads)?)?;
    m.add("SCREEN_WRITES", PyFrozenSet::new(m.py(), &SCREEN.writes)?)?;
    native_functions!(m; mcp_schemas)
}
