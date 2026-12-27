//! Bundle versioned catalogs like Codex models-manager. No environment values
//! or account settings are read here. Hosts bind them after authorization.
use indexmap::IndexSet;
use serde_json::Value;

pub const TOOLS: &str = include_str!("employee_tools.json");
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
