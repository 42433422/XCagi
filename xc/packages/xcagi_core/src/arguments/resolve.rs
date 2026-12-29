//! Codex mcp_tool_approval_templates preserves typed values. XCAGI also
//! requires a unique source row or the exact row selected in clarification.
use crate::plan::Record;

pub fn reference<R: Record>(
    outputs: &R,
    tokens: Vec<Option<String>>,
    expected: &str,
    selected: Option<&R>,
    get: impl Fn(&R, &str) -> Result<Option<R>, R::Error>,
) -> Result<(R, String), R::Error> {
    let missing = |reason: String| Ok((outputs.null(), reason));
    let head = tokens.first().map_or(Some(""), Option::as_deref);
    let Some(mut value) = head.map(|key| get(outputs, key)).transpose()?.flatten() else {
        let name = head.filter(|s| !s.is_empty()).unwrap_or("?");
        return missing(format!("引用的步骤 {name} 尚未完成"));
    };
    // Explicit [0], implicit list traversal and scalar extraction share one rule.
    macro_rules! single {
        () => {{
            let Some(mut rows) = value.list() else {
                return missing("的下标无法唯一确定".into());
            };
            let n = rows.len();
            if n == 0 {
                return missing("引用的前序结果为空".into());
            }
            let Some(row) = rows.find(|r| n == 1 || selected.is_some_and(|s| r.identical(s)))
            else {
                let reason = format!("引用的前序结果有 {n} 条，无法确定是哪一条");
                return Ok((value.clone(), reason));
            };
            row
        }};
    }
    'path: for part in tokens.into_iter().skip(1) {
        let Some(key) = part else {
            value = single!();
            continue;
        };
        // Preserve the historical bound for unwrapping a data envelope and row.
        for _ in 0..3 {
            if value.is_list() {
                value = single!();
                continue;
            }
            if let Some(item) = get(&value, &key)? {
                value = item;
                continue 'path;
            }
            let Some(data) = value.get("data")? else {
                break;
            };
            value = data;
            if matches!(key.as_str(), "data_preview" | "rows" | "items" | "result") {
                continue 'path;
            }
        }
        return missing(format!("在前序结果中找不到字段 {key}"));
    }
    if !(expected == "array" && value.is_list() || expected == "object" && value.is_object()) {
        if value.is_list() {
            value = single!();
        }
        if value.is_null() || value.equals("")? || value.is_object() || value.is_list() {
            return missing("没有解析出具体值".into());
        }
    }
    Ok((value, String::new()))
}

#[cfg(feature = "python")]
pub(super) fn register(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    use pyo3::{prelude::*, types::PyDict};
    type Obj<'p> = Bound<'p, PyAny>;
    #[pyfunction]
    fn reference_value<'p>(
        outputs: &Obj<'p>,
        tokens: Vec<Option<String>>,
        expected: &str,
        selected: &Obj<'p>,
    ) -> PyResult<(Obj<'p>, String)> {
        let get = |v: &Obj<'p>, key: &str| match v.cast::<PyDict>() {
            Ok(map) => map.get_item(key),
            Err(_) => Ok(None),
        };
        reference(outputs, tokens, expected, Some(selected), get)
    }
    m.add_function(wrap_pyfunction!(reference_value, m)?)
}
