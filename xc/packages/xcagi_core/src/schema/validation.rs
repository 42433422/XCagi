//! Follow Codex tools/src/json_schema.rs through properties, items and alternatives.
//! Draft 2020-12 still owns input acceptance. This pass applies legacy conversions
//! in declaration order and verifies XCAGI output envelopes.
use super::{allows_empty_value, type_matches};
use crate::{
    arguments::{normalize_field, numeric_bound_error, string_constraint_error},
    context::View,
    outcomes::Receipt,
};
use pyo3::{
    prelude::*,
    types::{PyDict, PyInt, PyTuple},
};
type Obj<'p> = Bound<'p, PyAny>;

fn empty(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_none()
        || (v.is_string() && !v.call_method0("strip")?.is_truthy()?)
        || ((v.is_object() || v.is_list() || v.is_instance_of::<PyTuple>()) && !v.is_truthy()?))
}

// A suspended parent retains its field iterator and branch cursor. Even very
// deep Mod schemas use bounded native stack space. Alternatives resume with
// the previous child's error, ordinary fields propagate it immediately.
struct Frame<'p> {
    schema: Obj<'p>,
    data: Obj<'p>,
    label: String,
    prefix: String,
    fields: Option<pyo3::types::iter::BoundDictIterator<'p>>,
    items: Option<(Obj<'p>, Obj<'p>, String, usize)>,
    exclusive: bool,
    next: usize,
    matched: usize,
}

impl<'p> Frame<'p> {
    fn new(schema: Obj<'p>, data: Obj<'p>, label: String, prefix: String) -> Self {
        Self {
            schema,
            data,
            label,
            prefix,
            fields: None,
            items: None,
            exclusive: false,
            next: 0,
            matched: 0,
        }
    }
}

struct Contract<'a, 'p> {
    check: &'a Obj<'p>,
    refs: &'a Obj<'p>,
    missing: &'a Obj<'p>,
}

impl<'p> Contract<'_, 'p> {
    fn deferred(&self, v: &Obj<'p>) -> PyResult<Option<String>> {
        if !self.refs.is_none() && v.is_string() && (v.contains("{{")? || v.contains("}}")?) {
            let err: Option<String> = self.check.call1((v, self.refs))?.extract()?;
            return Ok(Some(err.unwrap_or_default()));
        }
        Ok(None)
    }

    fn visit(&self, root: Frame<'p>) -> PyResult<String> {
        let mut stack = vec![root];
        let mut error = String::new();
        let mut limit = None;
        while let Some(frame) = stack.last_mut() {
            let mut child = None;
            error = self.advance(frame, &mut child, error)?;
            if let Some(next) = child {
                // Match the two Python frames per nested validation in the former host.
                if stack.len() >= 96 {
                    let max = match limit {
                        Some(n) => n,
                        None => *limit.insert(
                            next.data
                                .py()
                                .import("sys")?
                                .call_method0("getrecursionlimit")?
                                .extract::<usize>()?
                                / 2,
                        ),
                    };
                    if stack.len() >= max {
                        return Err(pyo3::exceptions::PyRecursionError::new_err(
                            "nested tool contract",
                        ));
                    }
                }
                stack.push(next);
            } else {
                stack.pop();
            }
        }
        Ok(error)
    }

    fn advance(
        &self,
        frame: &mut Frame<'p>,
        child: &mut Option<Frame<'p>>,
        mut last: String,
    ) -> PyResult<String> {
        let (schema, data, subject, path) =
            (&frame.schema, &frame.data, &frame.label, &frame.prefix);
        if !last.is_empty() && frame.next == 0 {
            return Ok(last);
        }
        let py = data.py();
        let get = |key: &Obj<'p>| match data.cast::<PyDict>() {
            Ok(p) => p.get_item(key),
            Err(_) => Ok(None),
        };
        macro_rules! reject {
            ($condition:expr, $message:literal) => {
                if $condition {
                    return Ok(format!($message));
                }
            };
        }
        let prefix = if path.is_empty() { "" } else { "." };
        let join = |k: &str| format!("{path}{prefix}{k}");
        if frame.fields.is_none() {
            let kind = schema.field("type")?;
            if !data.is_object()
                && (!kind.is_truthy()? || kind.str()?.call_method0("strip")?.eq("object")?)
            {
                return Ok(format!("{subject} 必须是 object"));
            }
            let props = schema
                .field("properties")?
                .cast_into::<PyDict>()
                .unwrap_or_else(|_| PyDict::new(py));
            let failed = subject == "工具输出" && data.no("success")?;
            for item in schema.field("required")?.list().into_iter().flatten() {
                let key = item.str()?;
                if failed && key != "success" {
                    continue;
                }
                if self.missing.is_truthy()? {
                    let full = join(&key.to_string_lossy());
                    if self.missing.contains(&key)?
                        || self.missing.contains(&full)?
                        || self.missing.contains(
                            py.import("re")?
                                .call_method1("sub", (r"\[(\d+)\]", r".\1", full))?,
                        )?
                    {
                        continue;
                    }
                }
                if let Some(v) = get(&key)? {
                    let prop = props.get_item(&key)?.unwrap_or_else(|| v.null());
                    if v.is_list() || v.is_object() || !empty(&v)? || allows_empty_value(&v, &prop)?
                    {
                        continue;
                    }
                }
                return Ok(format!("{subject} 缺少字段：{key}"));
            }
            if schema.no("additionalProperties")? {
                for key in data.try_iter()? {
                    let key = key?;
                    reject!(!props.contains(&key)?, "{subject} 存在未定义字段：{key}");
                }
            }
            if let Ok(deps) = schema.field("dependentRequired")?.cast::<PyDict>() {
                for (key, needs) in deps.iter() {
                    if empty(&data.call_method1("get", (key.str()?,))?)? {
                        continue;
                    }
                    for item in needs.list().into_iter().flatten() {
                        if empty(&data.call_method1("get", (item.str()?,))?)? {
                            return Ok(format!("{subject} 字段 {key} 需要同时提供 {item}"));
                        }
                    }
                }
            }
            frame.fields = Some(props.iter());
        }
        let nested = |prop: Obj<'p>, v: Obj<'p>, suffix: String| {
            Frame::new(prop, v, format!("{subject}.{suffix}"), join(&suffix))
        };
        loop {
            if let Some((spec, values, key, start)) = frame.items.take() {
                let item = spec.field("type")?;
                let expected = item.str()?;
                for i in start..values.len()? {
                    let v = values.get_item(i)?;
                    if let Some(error) = self.deferred(&v)? {
                        reject!(!error.is_empty(), "{subject} 字段 {key}[{i}]：{error}");
                        continue;
                    }
                    reject!(
                        item.is_truthy()? && !type_matches(&v, &expected),
                        "{subject} 字段 {key}[{i}] 类型错误，应为 {expected}"
                    );
                    if expected == "object" && v.is_object() {
                        *child = Some(nested(spec.clone(), v, format!("{key}[{i}]")));
                        frame.items = Some((spec, values, key, i + 1));
                        return Ok(String::new());
                    }
                }
            }
            let Some((key, prop)) = frame.fields.as_mut().and_then(Iterator::next) else {
                break;
            };
            let Ok(field) = prop.cast::<PyDict>() else {
                continue;
            };
            let Some(raw) = get(&key)?.filter(|v| !v.is_none()) else {
                continue;
            };
            if let Some(error) = self.deferred(&raw)? {
                reject!(!error.is_empty(), "{subject} 字段 {key}：{error}");
                continue;
            }
            let v = normalize_field(&raw, &key, field)?;
            if !v.is(&raw) {
                data.set_item(&key, &v)?;
            }
            let ty = prop.field("type")?;
            reject!(
                ty.is_truthy()? && !type_matches(&v, &ty),
                "{subject} 字段 {key} 类型错误，应为 {ty}"
            );
            let choices = prop.field("enum")?;
            if choices.is_list() && choices.is_truthy()? && !choices.contains(&v)? {
                return Ok(format!("{subject} 字段 {key} 不在允许范围内"));
            }
            for check in [numeric_bound_error, string_constraint_error] {
                let error = check(&key, &v, field)?;
                reject!(!error.is_empty(), "{subject} {error}");
            }
            if ty.eq("object")? && v.is_object() && prop.field("properties")?.is_truthy()? {
                *child = Some(nested(prop, v, key.to_string()));
                return Ok(String::new());
            }
            if !ty.eq("array")? {
                continue;
            }
            if !v.is_list() {
                continue;
            }
            let count = v.len()?;
            let length = |n| py.get_type::<PyInt>().call1((n,));
            if let Some(n) = prop.get("minItems")? {
                reject!(length(n)?.gt(count)?, "{subject} 字段 {key} 数量不足");
            }
            if let Some(n) = prop.get("maxItems")? {
                reject!(
                    length(n)?.lt(count)?,
                    "{subject} 字段 {key} 数量超限，请按契约拆分批次；原参数未截断"
                );
            }
            frame.items = Some((prop.field("items")?, v, key.to_string(), 0));
        }
        loop {
            let exclusive = frame.exclusive;
            let options = schema.field(if exclusive { "oneOf" } else { "anyOf" })?;
            if options.is_list() && options.is_truthy()? {
                if frame.next > 0 && last.is_empty() {
                    frame.matched += 1;
                }
                if exclusive || frame.matched == 0 {
                    while frame.next < options.len()? {
                        let branch = options.get_item(frame.next)?;
                        frame.next += 1;
                        if !branch.is_object() {
                            continue;
                        }
                        let target = if exclusive {
                            py.import("copy")?.call_method1("deepcopy", (data,))?
                        } else {
                            data.clone()
                        };
                        *child = Some(Frame::new(branch, target, subject.clone(), path.clone()));
                        return Ok(String::new());
                    }
                }
                if frame.matched != 1 {
                    return Ok(if exclusive {
                        format!("{subject} 必须且只能满足一个字段组合")
                    } else if last.is_empty() {
                        format!("{subject} 未满足任一必填组合")
                    } else {
                        last
                    });
                }
            }
            if exclusive {
                return Ok(String::new());
            }
            frame.exclusive = true;
            frame.next = 0;
            frame.matched = 0;
            last.clear();
        }
    }
}

#[pyfunction]
fn schema_payload_error<'p>(
    schema: &Obj<'p>,
    payload: &Obj<'p>,
    subject: &str,
    path_prefix: &str,
    reference_validator: &Obj<'p>,
    references: &Obj<'p>,
    missing: &Obj<'p>,
) -> PyResult<String> {
    Contract {
        check: reference_validator,
        refs: references,
        missing,
    }
    .visit(Frame::new(
        schema.clone(),
        payload.clone(),
        subject.into(),
        path_prefix.into(),
    ))
}
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(schema_payload_error, m)?)
}
