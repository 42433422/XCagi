//! XCAGI tool output contracts. Preserve the declaration and field order used
//! in planner prompts, including the two result shapes without a message.
use serde_json::Value;

pub fn catalog() -> Value {
    serde_json::from_str(crate::schema::output_catalog()).expect("validated tool schema catalog")
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn output_schemas() -> &'static str {
    crate::schema::output_catalog()
}

#[test]
fn nested_results_are_typed_and_independent() {
    let mut all = catalog();
    let tools = &mut all["tools"];
    let data = "/properties/data/properties/run_id/type";
    assert_eq!(
        tools["elt_import"]["preview"].pointer(data).unwrap(),
        "string"
    );
    tools["products"]["update"]["properties"]["data"] = Value::Null;
    assert_eq!(
        tools["materials"]["update"]["properties"]["data"]["type"],
        "object"
    );
    assert!(tools["sales"]["query"]["properties"]
        .get("message")
        .is_none());
}
