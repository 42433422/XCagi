//! Ordered workbook functions and their action-specific input schemas.
//! The host binds the active header rule, employee contracts and authorized actions.
pub mod attachments;
use crate::schema::object;
#[cfg(feature = "python")]
use pyo3::prelude::*;
use serde_json::{json, Value};

fn parameters(fields: Value, required: &[&str]) -> Value {
    // Preserve the public function order (properties before required).
    let mut parameters = object(required, fields);
    if let Value::Object(map) = &mut parameters {
        if let Some(required) = map.shift_remove("required") {
            map.insert("required".into(), required);
        }
    }
    parameters
}

fn value_match() -> Value {
    let text = [
        "text",
        "rich_text",
        "formula",
        "error",
        "date",
        "datetime",
        "time",
    ];
    let branch = |types: &[&str], state: &str, value: Value| {
        json!({"properties":{
            "value_type":{"enum":types}, "value_state":{"enum":[state]}, "value":value
        }})
    };
    json!({
        "type": "object",
        "required": ["value_type","value_state","value"],
        "additionalProperties": false,
        "properties": {
            "value_type": {"enum": ["number","duration_seconds","boolean","text","rich_text","formula","error","date","datetime","time","null","unknown"]},
            "value_state": {"enum":["present","empty_string","blank","unknown"]},
            "value": {"type":["string","number","boolean","null"], "minLength":0}
        },
        "oneOf": [
            branch(&["number","duration_seconds"], "present", json!({"type":"number"})),
            branch(&["boolean"], "present", json!({"type":"boolean"})),
            branch(&text, "present", json!({"type":"string","minLength":1,"maxLength":16384})),
            branch(&text, "empty_string", json!({"enum":[""]})),
            branch(&["null"], "blank", json!({"enum":[null]})),
            branch(&["unknown","formula"], "unknown", json!({"enum":[null]}))
        ],
        "description": "仅Excel read/view=cells：按原生value_type/value_state/value精确定位，必须同时指定sheet_name与expected_sha256；可与style_id及cell_range取交集。number的1和1.0相等，boolean与number严格区分；空字符串、显式blank和unknown不混合。formula匹配原公式，不能用缓存值代替。查询JSON最多16KiB，返回完整原单元格供精确回读。",
    })
}

fn analysis() -> Value {
    json!({
        "file_path": {"type":"string","description":"当前账号的上传 ID/文件名，或同原任务已核验的文件产物 URI；宿主核对归属和原文件哈希后读取，不需要猜测本机路径。"},
        "file_paths": {"type":"array","items":{"type":"string"},"maxItems":50,
            "description": "一次读取多个文件的路径列表（最多 50 个）。多文件盘点/预览优先用它，一次返回每个文件的行数、列名和样本行，避免逐个文件调用。每文件默认返回 20 行，可用 max_rows 调整（上限 200）。"},
        "sheet_name": {"type":"string","description":"工作表名称（Sheet名），用于读取特定工作表。如果用户选中了某个工作表，请使用此参数指定。"},
        "view": {"type":"string","enum":["table","sheets","cells","pages","regions","tables"],
            "description": "read默认table保持Excel原数据表；sheets列举工作表；Excel cells必须指定sheet_name。非Excel的pages/regions/tables/cells从data.items回读原生事实；tables仅列元数据，选定table_id后view=table可读取坐标行或查询统计，items.values是派生值。Word没有渲染页，扫描PDF仍partial。"},
        "cell_range": {"type":"string",
            "description": "Excel view=cells可选原生A1范围（如B2:Z100）；稀疏空隙不物化，显式空值/样式空白仍保留。非Excel使用page/table_id/fact_id定位。"},
        "value_match": value_match(),
        "style_id": {"type":"string","minLength":1,"maxLength":256,
            "description": "仅Excel read/view=cells：精确匹配先前原单元格的style_id，必须绑定同一原件expected_sha256与sheet_name。样式ID只在该原件中解释；可与value_match及cell_range取交集。"},
        "expected_sha256": {"type":"string","pattern":"^[0-9a-f]{64}$",
            "description": "原生事实分页延续时必须传前页source_sha256；源文件变化则拒绝拼接旧页。它不是授权凭据，每次仍校验原账号文件权限。"},
        "cursor": {"type":"string","maxLength":512,
            "description": "非Excel续页，以及Excel值/样式过滤续页，必须原样携带data.next_cursor及expected_sha256；Excel过滤续页还须next_offset。游标绑定解析版本、当前权限和完整筛选条件，不能跨账号、源版本或过滤条件复用。"},
        "page": {"type":"integer","minimum":1,"description":"非Excel原生页号（从1开始）；只适用于具有实际页或幻灯片的格式。"},
        "table_id": {"type":"string","maxLength":128,
            "description": "非Excel使用先前tables返回的稳定table_id，必须同时传expected_sha256；view=cells读取原事实，view=table按坐标读取/查询/统计整个选中表。"},
        "fact_id": {"type":"string","maxLength":128,
            "description": "非Excel精确读取先前返回的page_id/region_id/table_id/cell_id，必须同时传expected_sha256，保持原view。"},
        "row_range": {"type":"array","minItems":2,"maxItems":2,"items":{"type":"integer","minimum":1,"maximum":2147483647},
            "description": "非Excel选中table_id后的原生行号闭区间[start,end]，CSV/TSV按逻辑record号；不会隐式删除首行，请显式排除表头。"},
        "native_columns": {"type":"array","minItems":1,"maxItems":1000,"uniqueItems":true,"items":{"type":"integer","minimum":1,"maximum":2147483647},
            "description": "非Excel选中表的原生列号（从1开始），顺序即派生表列顺序；查询列名为c<原列号>。"},
        "column_types": {"type":"object","maxProperties":1000,"propertyNames":{"pattern":"^c[1-9][0-9]{0,9}$"},"additionalProperties":{"enum":["number"]},
            "description": "非Excel view=table的显式严格数值转换，如{c2:number}；非法/空字符串/布尔/非有限数和转换精度损失均拒绝，不静默改值或置空。未指定列保留原值。"},
        "header_row": {},
        "offset": {"type":"integer",
            "description": "分页起始项目（从0开始，默认0）。上一次结果has_more=true时传next_offset；非Excel续页同时传next_cursor与expected_sha256。"},
        "max_rows": {"type":"integer","description":"本次最多返回的数据行数（默认1000，Excel服务端可配置上限）；非Excel原生视图最多1000个项目且受响应字节预算限制。"},
        "action": {"type":"string","enum":["read","structure","query","aggregate","statistics"],
            "description": "操作类型：read读取数据、structure识别表头/列名/类型、query按自然语言或表达式查询、aggregate聚合统计、statistics统计信息"},
        "question": {"type":"string",
            "description": "当 action=query 时用自然语言描述要查什么（如「2026/9/30 之前购货金额合计」）。服务端会自动探测表头、解析中文日期与金额，无需写 pandas 语法。"},
        "query_expression": {"type":"string","description":"当 action=query 且已确认列名时可直接给 pandas query 表达式；不确定列名时改用 question。"},
        "group_by": {"type":"array","items":{"type":"string"},
            "description": "当 action=aggregate 时的分组列名；空数组表示全表汇总，指标由 metrics 指定"},
        "metrics": {"type":"array","items":{"type":"object","properties":{
            "column":{"type":"string"},
            "cell_range":{"type":"string","maxLength":23,"description":"无表头的单列 SUM 区域，如 C2:C100。该方式只接受单个指标，且不分组。"},
            "op":{"type":"string","enum":["sum","mean","count","min","max"]}
        }}, "description":"当 action=aggregate 时的聚合指标"},
    })
}

fn comparison() -> Value {
    json!({
        "action": {"type":"string","enum":["join","diff"],"description":"操作类型：join合并、diff差异对比"},
        "file_paths": {"type":"array","items":{"type":"string"},"description":"当 action=join 时，两个文件的路径列表 [file1, file2]"},
        "file_path_a": {"type":"string","description":"当 action=diff 时，第一个文件路径"},
        "file_path_b": {"type":"string","description":"当 action=diff 时，第二个文件路径"},
        "join_keys": {"type":"array","items":{"type":"string"},"description":"当 action=join 时，用于合并的列名列表"},
        "how": {"type":"string","enum":["inner","left","right","outer"],
            "description": "当 action=join 时，合并方式（默认 inner）"},
        "key_columns": {"type":"array","items":{"type":"string"},"description":"当 action=diff 时，用于对比的主键列名列表"},
    })
}

pub fn tools() -> Value {
    json!([
        {"type":"function", "function":{
            "name":"excel_analysis",
            "description":"分析 Excel 文件内容，支持读取、结构识别、查询、聚合等操作。多个文件需要同时预览或盘点时，read 直接传 file_paths 一次读取，不要逐文件调用。在需要处理 Excel 数据时必须先调用此工具获取文件内容。如果用户选中了特定工作表，请使用 sheet_name 参数指定工作表名称。不确定表头或列名时先用 action=structure 获取列名/类型/样例/日期列，再用 action=query 提自然语言问题。read/query/aggregate 单次默认返回 1000 行；当结果 has_more=true 时，用 next_offset 作为 offset 继续分页读取，直到 has_more=false。需要原生坐标、公式或隐藏表时，用 read 的 view=sheets 列举，再用 view=cells 和 sheet_name 读取稀疏原始单元格；分页必须绑定上页 source_sha256。非Excel先read的pages/regions/tables/cells；选定table_id及expected_sha256后，view=table可read/query/aggregate/statistics，按原生坐标列c1、c2使用完整选中数据，不推断表头。非Excel续页须next_cursor，数值转换须column_types显式指定。",
            "parameters": parameters(analysis(), &["file_path","action"])
        }},
        {"type":"function", "function":{
            "name":"excel_join_compare",
            "description":"合并或对比两个 Excel 文件的数据。支持 join（合并）和 diff（差异对比）两种操作。",
            "parameters": parameters(comparison(), &["action"])
        }},
    ])
}

pub fn schemas() -> Value {
    let mut read = analysis();
    let mut join = comparison();
    for fields in [&mut read, &mut join] {
        if let Value::Object(map) = fields {
            map.shift_remove("action");
        }
    }
    let mut shared = json!({});
    for key in [
        "view",
        "table_id",
        "expected_sha256",
        "cursor",
        "row_range",
        "native_columns",
        "column_types",
        "offset",
        "max_rows",
    ] {
        shared[key] = read[key].clone();
    }
    let mut read_input = parameters(read.clone(), &[]);
    read_input["anyOf"] = json!([{"required":["file_path"]},{"required":["file_paths"]}]);
    let mut diff = join.clone();
    join["file_paths"]["minItems"] = json!(2);
    join["file_paths"]["maxItems"] = json!(2);
    join["join_keys"]["minItems"] = json!(1);
    diff["key_columns"]["minItems"] = json!(1);
    json!({"shared":shared, "actions":[
        ["excel_analysis","read",read_input],
        ["excel_analysis","structure",parameters(read.clone(), &["file_path"])],
        ["excel_analysis","aggregate",parameters(read, &["file_path","metrics"])],
        ["excel_join_compare","join",parameters(join, &["file_paths","join_keys"])],
        ["excel_join_compare","diff",parameters(diff, &["file_path_a","file_path_b","key_columns"])]
    ]})
}

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use std::sync::LazyLock;
    #[pyfunction]
    fn valid_upload_ids(ids: &Bound<'_, PyAny>) -> bool {
        attachments::selection(ids)
    }
    #[pyfunction]
    fn owned_uploads<'py>(
        items: &Bound<'py, PyAny>,
        goals: bool,
    ) -> PyResult<Vec<attachments::Upload<Bound<'py, PyAny>>>> {
        attachments::records(items, goals)
    }
    m.add("MAX_UPLOADS", attachments::MAX_UPLOADS)?;
    m.add("MAX_ATTACHMENT_BYTES", attachments::MAX_ATTACHMENT_BYTES)?;
    m.add_function(wrap_pyfunction!(attachments::upload_read_limit, m)?)?;
    m.add_function(wrap_pyfunction!(valid_upload_ids, m)?)?;
    m.add_function(wrap_pyfunction!(owned_uploads, m)?)?;
    #[pyfunction]
    fn workbook_tools() -> &'static str {
        static TOOLS: LazyLock<String> = LazyLock::new(|| tools().to_string());
        &TOOLS
    }
    #[pyfunction]
    fn workbook_schemas() -> &'static str {
        static SCHEMAS: LazyLock<String> = LazyLock::new(|| schemas().to_string());
        &SCHEMAS
    }
    use crate::workbook_write::{employee_conditions, READER_ID, WRITER_ID};
    m.add("WORKBOOK_WRITER", WRITER_ID)?;
    m.add("WORKBOOK_READER", READER_ID)?;
    m.add(
        "WORKBOOK_WRITE_JSON",
        crate::workbook_write::writer().to_string(),
    )?;
    // Reference the employee's shared contract after decoding. An unbound
    // writer rejects every input until the host installs that contract.
    m.add(
        "WORKBOOK_EMPLOYEE_JSON",
        employee_conditions(Value::Bool(false)).to_string(),
    )?;
    m.add_function(wrap_pyfunction!(workbook_tools, m)?)?;
    m.add_function(wrap_pyfunction!(workbook_schemas, m)?)
}
