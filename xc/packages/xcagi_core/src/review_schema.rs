//! Codex tools/src/json_schema/traversal.rs distinguishes schema nodes from
//! instance values. Only declared review fields receive host constraints here.
//! No tenant-visible identifiers are retained between calls.
use indexmap::IndexMap;
use serde_json::{json, Value};

#[cfg_attr(feature = "python", derive(pyo3::FromPyObject), pyo3(from_item_all))]
pub struct Scope {
    pub batch: usize,
    pub sources: Vec<(String, Vec<String>)>,
    pub receipts: Vec<String>,
    pub plan: bool,
    pub delivery: bool,
    pub actions: Option<Vec<(String, Vec<String>)>>,
    pub navigation: Vec<String>,
    pub files: bool,
    pub blocks: Vec<String>,
    pub responses: Vec<String>,
}

fn require_enum(field: &mut Value, options: Value) -> Option<()> {
    let map = field.as_object_mut()?;
    map.shift_remove("default")?;
    map.shift_remove("anyOf")?;
    map.insert("enum".into(), options);
    Some(())
}

pub fn project(mut schema: Value, scope: Scope) -> Option<(String, Option<String>)> {
    let root = schema.get_mut("properties")?.as_object_mut()?;
    for key in ["goals", "violations", "uncovered_sources"] {
        root.get_mut(key)?
            .as_object_mut()?
            .insert("maxItems".into(), json!(scope.batch));
    }
    root.get_mut("feedback")?
        .as_object_mut()?
        .insert("maxLength".into(), json!(12000));
    if scope.delivery {
        require_enum(root.get_mut("plan_content")?, json!(["steps", "narrative"]))?;
    } else {
        root.shift_remove("plan_content")?;
    }
    if scope.files {
        root.get_mut("feedback_disposition")?
            .as_object_mut()?
            .shift_remove("default")?;
    }
    let required = schema.get_mut("required")?.as_array_mut()?;
    if scope.delivery {
        required.push(json!("plan_content"));
    }
    if scope.files {
        required.push(json!("feedback_disposition"));
    }
    let defs = schema.get_mut("$defs")?.as_object_mut()?;
    let mut assessment = defs.get_mut("GoalAssessment")?.take();
    let fields = assessment.get_mut("properties")?.as_object_mut()?;
    let mut receipts = vec!["response".to_owned()];
    receipts.extend(scope.receipts);
    fields
        .get_mut("evidence_ids")?
        .get_mut("items")?
        .as_object_mut()?
        .insert("enum".into(), json!(receipts));
    let mut groups = IndexMap::<Vec<String>, Vec<String>>::new();
    let mut ids = Vec::new();
    for (id, kinds) in scope.sources {
        ids.push(id.clone());
        groups.entry(kinds).or_default().push(id);
    }
    fields
        .get_mut("source_id")?
        .as_object_mut()?
        .insert("enum".into(), json!(ids));
    let response = json!({"items":{"const":"response"},"maxItems":1});
    let mut rules = vec![json!({
        "if":{"properties":{"kind":{"enum":["reply","planned_action"]}}},
        "then":{"properties":{"evidence_ids":response}}
    })];
    for (kinds, ids) in groups {
        let mut bound = json!({"properties":{"kind":{"enum":kinds}}});
        if kinds == ["reply", "constraint"] {
            bound["properties"]["status"] = json!({"enum":["satisfied","unmet"]});
            bound["properties"]["evidence_ids"] = response.clone();
            bound["if"] = json!({"properties":{"kind":{"const":"constraint"}}});
            bound["then"] = json!({"properties":{"evidence_ids":{"minItems":1}}});
        }
        rules.push(json!({"if":{"properties":{"source_id":{"enum":ids}}},"then":bound}));
    }
    fields
        .get_mut("kind")?
        .get_mut("enum")?
        .as_array_mut()?
        .retain(|kind| {
            if scope.plan {
                kind != "read" && kind != "write"
            } else {
                kind != "planned_action"
            }
        });
    if let Some(actions) = scope.actions.filter(|_| scope.plan) {
        if actions.is_empty() {
            fields
                .get_mut("planned_calls")?
                .as_object_mut()?
                .insert("maxItems".into(), json!(0));
        } else {
            let pairs = actions
                .into_iter()
                .map(|(tool, actions)| {
                    json!({
                        "properties":{"tool_id":{"const":tool},"action":{"enum":actions}}
                    })
                })
                .collect();
            defs.get_mut("PlannedToolCall")?
                .as_object_mut()?
                .insert("oneOf".into(), Value::Array(pairs));
        }
    }
    if scope.navigation.is_empty() {
        fields.shift_remove("planned_navigation")?;
        defs.shift_remove("PlannedNavigation")?;
    } else {
        defs.get_mut("PlannedNavigation")?
            .pointer_mut("/properties/navigation_id")?
            .as_object_mut()?
            .insert("enum".into(), json!(scope.navigation));
    }
    if scope.files {
        require_enum(
            fields.get_mut("file_basis")?,
            json!(["independent", "passages", "complete"]),
        )?;
        rules.push(json!({"if":{"properties":{"kind":{"enum":["read","reply"]}}},"then":{"required":["file_basis"]}}));
        if scope.blocks.is_empty() || scope.responses.is_empty() {
            let citations = fields.get_mut("file_citations")?.as_object_mut()?;
            citations.insert("maxItems".into(), json!(0));
            citations.insert("items".into(), json!(false));
            defs.shift_remove("FileCitation")?;
        } else {
            defs.insert(
                "FileCitation".into(),
                json!({
                    "type":"object","additionalProperties":false,
                    "required":["source_block_id","response_block_id"],
                    "properties":{
                        "source_block_id":{"type":"string","enum":scope.blocks},
                        "response_block_id":{"type":"string","enum":scope.responses}
                    }
                }),
            );
        }
    } else {
        fields.shift_remove("file_basis")?;
        fields.shift_remove("file_citations")?;
        defs.shift_remove("FileCitation")?;
    }
    assessment["allOf"] = Value::Array(rules);
    defs.insert("GoalAssessment".into(), assessment);
    let advertised = schema.to_string();
    // Format retry validates citations. Source identity stays with the host
    // even when the transport accepts a syntactically correct response.
    if !scope.files {
        return Some((advertised, None));
    }
    let assessment = schema.pointer_mut("/$defs/GoalAssessment")?;
    for key in ["source_id", "goal_id"] {
        assessment["properties"][key]
            .as_object_mut()?
            .shift_remove("enum");
    }
    assessment["allOf"]
        .as_array_mut()?
        .retain(|rule| rule.pointer("/if/properties/source_id").is_none());
    Some((advertised, Some(schema.to_string())))
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub(crate) fn goal_review_schemas(
    template: &str,
    scope: Scope,
) -> pyo3::PyResult<(String, Option<String>)> {
    serde_json::from_str(template)
        .ok()
        .and_then(|s| project(s, scope))
        .ok_or_else(|| {
            pyo3::exceptions::PyValueError::new_err("Invalid goal review schema template")
        })
}
