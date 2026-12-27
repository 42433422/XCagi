//! Versioned training tasks. Store each instruction once and derive the
//! checklist from the very same guide the client displays.
use serde_json::{json, Value};

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn tutorial_courses() -> (u32, String) {
    const VERSION: u32 = 5;
    let mut courses: Vec<Value> = serde_json::from_str(include_str!("tutorial.json")).unwrap();
    for course in &mut courses {
        let steps = course["steps"].take();
        course.as_object_mut().unwrap().shift_remove("steps");
        course["version"] = json!(VERSION);
        course["steps"] = steps;
        for step in course["steps"].as_array_mut().unwrap() {
            let mut checklist = Vec::new();
            for action in step["guide_actions"].as_array_mut().unwrap() {
                checklist.push(action["instruction"].clone());
                for key in ["target_selector", "expected_input"] {
                    if action[key].is_null() {
                        action[key] = json!("")
                    }
                }
            }
            let fields = step.as_object_mut().unwrap();
            // Insert derived fields in the established wire order.
            fields.shift_insert(10, "required".into(), json!(true));
            fields.shift_insert(14, "action_checklist".into(), Value::Array(checklist));
            if step["principle"].is_null() {
                step["principle"] = json!("")
            }
        }
    }
    (VERSION, serde_json::to_string(&courses).unwrap())
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn observed_tutorial_execution(payload: &pyo3::Bound<'_, pyo3::PyAny>) -> pyo3::PyResult<bool> {
    use crate::verification::{child, text};
    use pyo3::{
        prelude::*,
        types::{PyDict, PyList},
    };
    let Ok(run) = payload.cast::<PyDict>() else {
        return Ok(false);
    };
    if child(run, "final_output")?.is_none_or(|d| d.is_empty()) {
        return Ok(false);
    }
    for (key, field, value) in [
        ("steps", "status", "completed"),
        ("tool_calls", "status", "completed"),
        ("events", "event_type", "run.completed"),
    ] {
        if let Some(items) = run
            .get_item(key)?
            .and_then(|items| items.cast_into::<PyList>().ok())
        {
            for item in items.iter() {
                if let Ok(row) = item.cast::<PyDict>() {
                    if text(row, field, value)? {
                        return Ok(true);
                    }
                }
            }
        }
    }
    Ok(false)
}

#[test]
fn prerequisites_precede_their_tasks() {
    let mut seen = std::collections::HashSet::new();
    let rows: Vec<Value> = serde_json::from_str(&tutorial_courses().1).unwrap();
    for row in &rows {
        for prerequisite in row["prerequisite_ids"].as_array().unwrap() {
            assert!(seen.contains(prerequisite.as_str().unwrap()));
        }
        assert!(seen.insert(row["id"].as_str().unwrap()));
        for step in row["steps"].as_array().unwrap() {
            assert!(!step["verifier"].as_str().unwrap().is_empty());
            assert!(!step["action_checklist"].as_array().unwrap().is_empty());
        }
    }
}
