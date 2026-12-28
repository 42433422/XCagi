//! XCAGI's ordered workbook plan. Preserve Draft 2020-12 dependencies and
//! formula evidence beyond the provider schema subset in Codex tools/json_schema.
use serde_json::{json, Value};

fn phase(name: &str, required: Value, optional: Value) -> Value {
    let mut properties = json!({"phase":{"const":name}});
    let fields = properties.as_object_mut().unwrap();
    let Value::Object(required) = required else {
        unreachable!("named fields")
    };
    fields.extend(required);
    let keys: Vec<_> = fields.keys().cloned().collect();
    if let Value::Object(extra) = optional {
        fields.extend(extra);
    }
    json!({"type":"object","additionalProperties":false,"required":keys,"properties":properties})
}

pub fn writer() -> Value {
    let text = json!({"type":"string","minLength":1});
    let row = json!({"type":"integer","minimum":1,"maximum":1048576});
    let column = json!({"type":"string","pattern":"^[A-Za-z]{1,3}$"});
    let reference = json!({"type":"string","pattern":"^[A-Za-z]{1,3}[1-9][0-9]*$"});
    let color = json!({"type":"string","pattern":"^[0-9A-Fa-f]{6}$"});
    let range = json!({"type":"string","pattern":"^\\$?[A-Za-z]{1,3}\\$?[1-9][0-9]{0,6}(:\\$?[A-Za-z]{1,3}\\$?[1-9][0-9]{0,6})?$"});
    let names = json!({"type":"array","items":text,"minItems":1,"maxItems":1000});
    let described_range = |description: &str| {
        let mut spec = range.clone();
        spec["description"] = json!(description);
        spec
    };
    let writes = |formula: bool| {
        let mut target = json!({ "sheet":text, "ref":reference, "row":row,
            "col":{"type":"integer","minimum":1,"maximum":16384}, "number_format":{"type":"string"} });
        let key = if formula {
            target["formula"] = json!({"type":"string","pattern":"^=","maxLength":8192});
            "formula"
        } else {
            target["value"] = json!({"type":["string","number","boolean","null"]});
            target["value_type"] =
                json!({"enum":["auto","string","str","number","date","datetime"]});
            "value"
        };
        json!({"type":"array","minItems":1,"maxItems":10000,"items":{
            "type":"object","additionalProperties":false,"required":["sheet",key],
            "anyOf":[{"required":["ref"]},{"required":["row","col"]}],"properties":target
        }})
    };
    let mut table = phase(
        "create_table",
        json!({"sheet":text,
            "range":described_range("含标题和数据行；sum_column 另占下一行"),
            "name":{"type":"string","minLength":1,"maxLength":255,"description":"Excel 表名以字母、下划线或反斜杠开头，其余可用字母、数字、下划线和点"}}),
        json!({"sum_column":{"type":"string","minLength":1,"description":"需要合计行时提供求和列标题"},
            "calculated_column":{"type":"string","minLength":1,"description":"需要计算列时提供列标题"},
            "calculated_formula":{"type":"string","pattern":"^=.","maxLength":8192,"description":"计算列公式；没有 calculated_column 时沿用 sum_column"},
            "banded_rows":{"type":"boolean","description":"开启可打印且随表格扩展的隔行底纹"}}),
    );
    table["dependentRequired"] = json!({"calculated_column":["calculated_formula"]});
    table["if"] = json!({"required":["calculated_formula"]});
    table["then"] =
        json!({"anyOf":[{"required":["calculated_column"]},{"required":["sum_column"]}]});
    let mut styles = phase(
        "cell_styles",
        json!({"sheet":text,
            "range":described_range("应用样式的连续区域，如 A1:F1 或 A1:F20")}),
        json!({"number_format":text, "bold":{"type":"boolean"}, "horizontal":{"enum":["left","center","right"]},
            "vertical":{"enum":["top","center","bottom"]}, "fill_color":color,
            "border":{"const":"thin","description":"区域内每格四边细边框"},
            "font_size":{"type":"number","minimum":1,"maximum":409}}),
    );
    styles["anyOf"] = Value::Array(
        styles["properties"]
            .as_object()
            .unwrap()
            .keys()
            .skip(styles["required"].as_array().unwrap().len())
            .map(|key| json!({"required":[key]}))
            .collect(),
    );
    let required = |name, fields| phase(name, fields, Value::Null);
    let phases = vec![
        required("clear_ranges", json!({"ranges":names})),
        required("cell_writes", json!({"writes":writes(false)})),
        required("formula_writes", json!({"writes":writes(true)})),
        required("retain_sheets", json!({"names":names})),
        required("remove_sheets", json!({"names":names})),
        table,
        required(
            "create_combo_chart",
            json!({"sheet":{"type":"string","minLength":1,"description":"图表所在的新工作表"}, "source_sheet":text,
            "categories":range, "bar_values":range,
            "line_values":described_range("累计占比所在的单列范围（0 到 1 表示 0% 到 100%）"),
            "title":text, "bar_title":text, "line_title":text}),
        ),
        styles,
        required(
            "create_sheet",
            json!({"sheet":{"type":"string","minLength":1,"maxLength":31,"pattern":"^[^\\\\/*?:\\[\\]\\x00-\\x1f]+$"}}),
        ),
        required(
            "insert_rows",
            json!({"sheet":text, "row":row, "count":{"type":"integer","minimum":1,"maximum":10000}}),
        ),
        required("merge_cells", json!({"sheet":text, "range":range})),
        required(
            "set_row_height",
            json!({"sheet":text, "row":row, "height":{"type":"number","minimum":0.25,"maximum":409}}),
        ),
        required(
            "set_column_width",
            json!({"sheet":text, "column":column, "width":{"type":"number","exclusiveMinimum":0,"maximum":255}}),
        ),
        required("freeze_panes", json!({"sheet":text, "ref":reference})),
        required(
            "conditional_format",
            json!({"sheet":text, "range":range, "rule":{"const":"top_percent"},
            "percent":{"type":"integer","minimum":1,"maximum":100}, "color":color}),
        ),
        required(
            "conditional_format",
            json!({"sheet":text, "range":range, "rule":{"const":"less_than"}, "threshold":{"type":"number"},
            "color":color}),
        ),
        required(
            "conditional_format",
            json!({"sheet":text, "range":range, "rule":{"const":"duplicate_rows"}, "key_column":column, "color":color}),
        ),
        required(
            "data_validation",
            json!({"sheet":text, "range":range, "rule":{"const":"list"}, "source_sheet":text, "source_range":range,
            "name":{"type":"string","pattern":"^[A-Za-z_][A-Za-z0-9_]{0,254}$"}, "error":text}),
        ),
        required(
            "data_validation",
            json!({"sheet":text, "range":range, "rule":{"const":"whole"}, "minimum":{"type":"integer"},
            "maximum":{"type":"integer"}, "error":text}),
        ),
        required(
            "print_layout",
            json!({"sheet":text, "range":range, "orientation":{"enum":["portrait","landscape"]},
            "paper":{"enum":["A4","letter"]}, "margins":{"enum":["normal","narrow","wide"]},
            "title_first_row":row, "title_last_row":row,
            "fit_width":{"type":"integer","minimum":1,"maximum":10},
            "footer":{"type":"string","minLength":1,"description":"居中页脚，&P 表示当前页，&N 表示总页数"}}),
        ),
    ];
    json!({
        "type":"object","additionalProperties":false,"required":["template_path","plan"],
        "properties":{
            "template_path":{"type":"string","minLength":1,"description":"当前账号的上传 ID/文件名，或同原任务已核验的工作簿产物 URI"},
            "output_name":{"type":"string","maxLength":255,"pattern":"^[^/\\\\\\x00-\\x1f\\x7f<>:\"|?*]+\\.[xX][lL][sS][xXmM]$","description":"下载文件名，不含路径，扩展名与模板完全同类"},
            "user_request":{"type":"string"},
            "plan":{"type":"object","additionalProperties":false,"required":["plan_version","phases"],
                "properties":{
                    "plan_version":{"const":1},
                    "template":{"type":"object","additionalProperties":false,"properties":{"sheet_names":names}},
                    "protected_ranges":{"type":"array","items":text,"maxItems":1000},
                    "phases":{"type":"array","minItems":1,"maxItems":100,"items":{"oneOf":phases}},
                    "expected":{"type":"object","description":"原 QC 比对计划格数/数值合计；formula_values 只填写原目标给出的独立数值要求，冻结后由真实计算引擎核对，不能以执行者自述证明正确",
                        "properties":{"formula_values":{"type":"array","minItems":1,"maxItems":10000,
                            "items":{"type":"object","additionalProperties":false,"required":["sheet","ref","value"],
                                "properties":{"sheet":text,"ref":reference,"value":{"type":["string","number","boolean"]},
                                "abs_tolerance":{"type":"number","minimum":0}}}}}}
                }}
        }
    })
}

pub const WRITER_ID: &str = "excel-template-write-employee";
pub const READER_ID: &str = "excel-full-read-employee";

pub fn employee_conditions(write: Value) -> Value {
    let sources = ["upload_id", "file_path", "path", "excel_path"]
        .map(|key| json!({"required":[key],"properties":{(key):{"type":"string","minLength":1}}}));
    let read = json!({"type":"object","anyOf":sources});
    Value::Array([(WRITER_ID,write),(READER_ID,read)].into_iter().map(|(id,schema)|{
        let aliases = crate::employee::ID_KEYS.map(|key|
            json!({"required":[key],"properties":{(key):{"const":id}}}));
        json!({"if":{"anyOf":aliases},"then":{"required":["input"],"properties":{"input":schema}}})
    }).collect())
}

#[test]
fn employee_inputs_keep_cell_and_formula_writes_distinct() {
    let conditions = employee_conditions(writer());
    let schema = &conditions[0]["then"]["properties"]["input"];
    let phases = &schema["properties"]["plan"]["properties"]["phases"]["items"]["oneOf"];
    assert_eq!(phases.as_array().unwrap().len(), 20);
    for (index, field) in [(1, "value"), (2, "formula")] {
        let row = &phases[index]["properties"]["writes"]["items"];
        assert_eq!(row["required"], json!(["sheet", field]));
        assert_eq!(row["additionalProperties"], false);
    }
    for rule in conditions.as_array().unwrap() {
        assert_eq!(
            rule["if"]["anyOf"].as_array().unwrap().len(),
            crate::employee::ID_KEYS.len()
        );
    }
}
