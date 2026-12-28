//! Bundle versioned catalogs like Codex models-manager. No environment values
//! or account settings are read here. Hosts bind them after authorization.
use indexmap::IndexSet;
use serde_json::Value;

pub const TOOLS: &str = include_str!("employee_tools.json");
pub const WORKFORCE_DEFAULTS: &str = include_str!("workforce_defaults.json");

// Codex ext/goal/src/steering.rs bundles immutable goal guidance. Preserve
// XCAGI's exact UTF-8 prompt and leave its evolvable policy in the host.
pub fn goal_instructions() -> String {
    serde_json::from_str::<Vec<String>>(include_str!("goal_instructions.json"))
        .expect("valid goal guidance")
        .concat()
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn intent_catalog() -> Vec<(String, String, Vec<String>)> {
    serde_json::from_str(include_str!("intent_catalog.json")).expect("valid intent catalog")
}

const MODELS: &str = include_str!("employee_models.json");

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn employee_models() -> (&'static str, Vec<String>, Vec<String>) {
    let catalog: Value = serde_json::from_str(MODELS).expect("valid model catalog");
    let profiles = catalog["profiles"].as_array().expect("provider list");
    let mut keys = IndexSet::new();
    for profile in profiles {
        for key in profile["env_keys"].as_array().expect("provider keys") {
            keys.insert(key.as_str().expect("environment name"));
        }
    }
    for field in ["base_url_env", "model_env"] {
        keys.extend(
            profiles
                .iter()
                .filter_map(|p| p[field].as_str())
                .filter(|s| !s.is_empty()),
        );
    }
    for key in catalog["extra_env"].as_array().expect("host keys") {
        keys.insert(key.as_str().expect("environment name"));
    }
    let secret = keys
        .iter()
        .filter(|name| {
            ["API_KEY", "PAT", "SECRET"]
                .iter()
                .any(|part| name.contains(part))
        })
        .map(|name| name.to_string())
        .collect();
    (
        MODELS,
        keys.into_iter().map(str::to_owned).collect(),
        secret,
    )
}

/// Only the built-in templates live here. Visibility and customer content
/// are bound per request by the host.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn starter_templates() -> String {
    type Field = (String, String, bool);
    let mut rows: Vec<Value> =
        serde_json::from_str(include_str!("starter_templates.json")).unwrap();
    for row in &mut rows {
        let fields: Vec<Field> = serde_json::from_value(row["fields"].take()).unwrap();
        row["fields"] = fields.into_iter().map(|(key,label,required)| {
            serde_json::json!({"key":key,"label":label,"required":required,"editable":true})
        }).collect();
    }
    serde_json::to_string(&rows).unwrap()
}

#[test]
fn host_and_provider_keys_share_one_ordered_namespace() {
    let assignments: std::collections::HashMap<String, Vec<String>> =
        serde_json::from_str(TOOLS).unwrap();
    assert!(assignments.contains_key("llm-ops-engineer"));
    let (_, keys, secret) = employee_models();
    assert_eq!(keys[0], "OPENAI_API_KEY");
    assert_eq!(keys.iter().filter(|k| *k == "OPENAI_API_KEY").count(), 1);
    assert!(secret.iter().any(|s| s == "XCAUTO_PAT"));
    assert!(!secret.iter().any(|s| s == "OPENAI_BASE_URL"));
}
