//! Codex handlers rewrite object arguments before dispatch. XCAGI binds
//! protected fields to the authenticated host, then validates the contract.
use crate::context::View;
use serde_json::{value::RawValue, Map, Value};
use std::collections::{HashMap, HashSet};

trait Schema: View {
    fn contains(&self, key: &'static str) -> Result<bool, Self::Error>;
    fn identity(&self) -> usize;
}

impl Schema for &Value {
    fn contains(&self, key: &'static str) -> Result<bool, Self::Error> {
        Ok(match self {
            Value::Object(map) => map.contains_key(key),
            Value::String(text) => text.contains(key),
            _ => self.any(|v| Ok(v == key))?,
        })
    }
    fn identity(&self) -> usize {
        std::ptr::from_ref(*self) as usize
    }
}

// Remove controls before any schema access, including when the schema is absent.
fn bind<S: Schema>(
    schema: &S,
    context: &S,
    mut change: impl FnMut(&'static str, Option<S>) -> Result<(), S::Error>,
) -> Result<(), S::Error> {
    for key in CONTROL {
        change(key, None)?;
    }
    let declared = schema.get("properties")?.filter(View::is_object);
    let required = schema.get("required")?;
    for key in ["user_id", "tenant_id"] {
        if declared
            .as_ref()
            .map(|p| p.get(key))
            .transpose()?
            .flatten()
            .is_none()
        {
            change(key, None)?;
        }
        if let (Some(fields), Some(value)) = (&required, context.get(key)?) {
            if fields.truthy()? && fields.contains(key)? && !value.is_null() && !value.equals("")? {
                change(key, Some(value))?;
            }
        }
    }
    Ok(())
}

pub fn bind_tool_arguments(
    params: &mut Map<String, Value>,
    schema: &Value,
    context: &Value,
) -> Result<(), &'static str> {
    let mut valid = !matches!(
        schema.get("required"),
        Some(Value::Bool(true) | Value::Number(_))
    );
    bind(&schema, &context, |key, value| {
        match value {
            None => {
                params.shift_remove(key);
            }
            Some(value) => {
                let bound = match (key, value) {
                    ("user_id", Value::String(_)) | ("tenant_id", _) => value.clone(),
                    ("user_id", Value::Number(n)) if !n.is_f64() => Value::String(n.to_string()),
                    ("user_id", Value::Bool(b)) => {
                        Value::String(if *b { "True" } else { "False" }.into())
                    }
                    _ => {
                        params.shift_remove(key);
                        valid = false;
                        return Ok(());
                    }
                };
                params.insert(key.into(), bound);
            }
        }
        Ok(())
    })
    .unwrap();
    if valid {
        Ok(())
    } else {
        Err("invalid required fields or authenticated identity")
    }
}

fn branches<S: Schema>(schema: &S) -> Result<Vec<S>, S::Error> {
    let mut out = vec![];
    for name in ["allOf", "anyOf", "oneOf"] {
        if let Some(rows) = schema.get(name)? {
            rows.any(|v| {
                if v.is_object() {
                    out.push(v)
                }
                Ok(false)
            })?;
        }
    }
    Ok(out)
}

// Merge in depth-first declaration order. A shared subtree may legitimately
// occur in multiple branches. Only an ancestor constitutes a cycle.
fn properties<S: Schema>(
    schema: S,
    mut merge: impl FnMut(S) -> Result<(), S::Error>,
) -> Result<bool, S::Error> {
    let mut stack = vec![(schema, false)];
    let mut active = HashSet::new();
    while let Some((node, leave)) = stack.pop() {
        if leave {
            active.remove(&node.identity());
            continue;
        }
        if !active.insert(node.identity()) {
            return Ok(false);
        }
        if let Some(fields) = node.get("properties")?.filter(View::is_object) {
            merge(fields)?;
        }
        let children = branches(&node)?;
        stack.push((node, true));
        stack.extend(children.into_iter().rev().map(|s| (s, false)));
    }
    Ok(true)
}

enum Rule<S> {
    Keep,
    Numeric(bool),
    Object,
    Array(S),
}
fn rule<S: Schema>(schema: &S, item: &impl View) -> Result<Rule<S>, S::Error> {
    if !schema.is_object() {
        return Ok(Rule::Keep);
    }
    let declared = schema.field("type")?;
    let mut kind = declared.string();
    if declared.is_list() {
        if item.is_string() && declared.contains("string")? {
            return Ok(Rule::Keep);
        }
        for name in ["integer", "number", "object", "array", "string", "boolean"] {
            if declared.contains(name)? {
                kind = Some(name);
                break;
            }
        }
    }
    match kind {
        Some("integer" | "number") if item.is_string() => {
            Ok(Rule::Numeric(kind == Some("integer")))
        }
        None | Some("object") if item.is_object() => Ok(Rule::Object),
        None | Some("array") if item.is_list() => {
            // Explicit null, even in an earlier branch, ends the search.
            let mut child = schema.get("items")?;
            if child.is_none() {
                for branch in branches(schema)? {
                    child = branch.get("items")?;
                    if child.is_some() {
                        break;
                    }
                }
            }
            if let Some(child) = child {
                if child.truthy()? {
                    return Ok(Rule::Array(child));
                }
            }
            Ok(Rule::Keep)
        }
        _ => Ok(Rule::Keep),
    }
}

// One optional sign, one optional decimal separator. The host supplies its
// Unicode decimal table so upgrading Python cannot change historical inputs.
fn decimal_shape(text: &str, integer: bool) -> Option<(&str, &str)> {
    let body = text.strip_prefix('-').unwrap_or(text);
    let (whole, frac) = if !integer {
        body.split_once('.').unwrap_or((body, ""))
    } else {
        (body, "")
    };
    (!whole.is_empty() || !frac.is_empty()).then_some((whole, frac))
}

fn digit(ch: char) -> Option<char> {
    if ch.is_ascii() {
        return ch.is_ascii_digit().then_some(ch);
    }
    static ND: std::sync::LazyLock<regex::Regex> =
        std::sync::LazyLock::new(|| regex::Regex::new(r"^\d$").unwrap());
    let decimal = |c: char| ND.is_match(c.encode_utf8(&mut [0; 4]));
    if !decimal(ch) {
        return None;
    }
    // Unicode Nd groups consist of consecutive runs of ten digits.
    let mut start = ch as u32;
    while char::from_u32(start - 1).is_some_and(decimal) {
        start -= 1
    }
    char::from_digit((ch as u32 - start) % 10, 10)
}

/// Lossless numeric token for callers retaining raw model arguments. A
/// 120-digit integer must never pass through serde_json's f64 fallback.
pub fn numeric_literal(raw: &str, integer: bool) -> Option<Box<RawValue>> {
    let text = raw.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c));
    let (whole, frac) = decimal_shape(text, integer)?;
    let whole: String = whole.chars().map(digit).collect::<Option<_>>()?;
    let whole = whole.trim_start_matches('0');
    let mut number = String::new();
    if text.starts_with('-') && (!integer || !whole.is_empty()) {
        number.push('-');
    }
    number.push_str(if whole.is_empty() { "0" } else { whole });
    if !integer {
        number.push('.');
        if frac.is_empty() {
            number.push('0')
        } else {
            number.push_str(&frac.chars().map(digit).collect::<Option<String>>()?);
        }
    }
    RawValue::from_string(number).ok()
}

pub fn coerce_schema_scalars(schema: &Value, mut value: Value) -> Result<Value, &'static str> {
    let mut stack = vec![(schema, &mut value)];
    while let Some((spec, item)) = stack.pop() {
        let start = stack.len();
        match rule(&spec, &&*item).unwrap() {
            Rule::Keep => continue,
            Rule::Numeric(integer) => {
                if let Some(number) = numeric_literal(item.as_str().unwrap(), integer) {
                    let raw = number.get();
                    *item = if integer {
                        raw.parse::<u64>()
                            .map(Value::from)
                            .or_else(|_| raw.parse::<i64>().map(Value::from))
                            .map_err(|_| "integer requires raw JSON")?
                    } else {
                        Value::Number(
                            serde_json::Number::from_f64(
                                raw.parse().map_err(|_| "invalid number")?,
                            )
                            .ok_or("non-finite number")?,
                        )
                    }
                }
            }
            Rule::Object => {
                let mut fields = HashMap::new();
                properties(spec, |props| {
                    fields.extend(props.as_object().unwrap().iter());
                    Ok(())
                })
                .unwrap();
                for (key, v) in item.as_object_mut().unwrap() {
                    if let Some(&child) = fields.get(key) {
                        stack.push((child, v));
                    }
                }
            }
            Rule::Array(child) => {
                stack.extend(item.as_array_mut().unwrap().iter_mut().map(|v| (child, v)))
            }
        }
        stack[start..].reverse();
    }
    Ok(value)
}

// Host-only controls never enter the tool's argument contract. Declared
// business IDs may be passed through, but required IDs use the bound actor.
pub const CONTROL: [&str; 8] = [
    "skip_approval",
    "auto_approve",
    "approved",
    "permission",
    "permissions",
    "system_prompt",
    "employee_tool_allowlist",
    "_actor_authorization",
];
pub const IDENTITY: [&str; 10] = [
    "tenant_id",
    "user_id",
    "actor_id",
    "mod_id",
    "active_mod_id",
    "_runtime_context",
    "_actor_authorization",
    "_mod_authorization",
    "local_user_id",
    "authenticated_local_user_id",
];

/// Validate the full lexical stream. None denotes a unique-row selection,
/// never a positional index. Reject malformed tokens before any dispatch.
pub fn reference_tokens(
    tokens: Vec<(String, String, String)>,
    limit: usize,
) -> Result<Vec<Option<String>>, &'static str> {
    let mut path = Vec::new();
    let last = tokens.len().saturating_sub(1);
    for (i, (index, field, invalid)) in tokens.into_iter().enumerate() {
        if !invalid.is_empty() {
            return Err("");
        }
        if !index.is_empty() {
            if index.chars().count() > limit || !index.chars().all(|ch| digit(ch) == Some('0')) {
                return Err("引用的下标无法唯一确定");
            }
            path.push(None);
        } else if !path.is_empty()
            || i == last
            || !matches!(
                field.as_str(),
                "node_outputs" | "outputs" | "steps" | "nodes"
            )
        {
            path.push(Some(field));
        }
    }
    Ok(path)
}

pub mod resolve;
#[cfg(feature = "python")]
pub(crate) use python::{normalize_field, numeric_bound_error, register, string_constraint_error};
#[cfg(feature = "python")]
mod python {
    use super::{Rule, CONTROL, IDENTITY};
    use crate::schema::type_matches;
    use pyo3::{
        exceptions::PyRecursionError,
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString, PyTuple},
    };
    use std::collections::HashSet;
    type Obj<'py> = Bound<'py, PyAny>;
    type Site<'py> = (Bound<'py, PyTuple>, Obj<'py>);

    #[pyfunction]
    fn reference_tokens(
        tokens: Vec<(String, String, String)>,
        limit: usize,
    ) -> PyResult<Vec<Option<String>>> {
        super::reference_tokens(tokens, limit).map_err(pyo3::exceptions::PyValueError::new_err)
    }

    /// Walk in input order. Shared subtrees can appear at distinct paths; an
    /// actual cycle must never exhaust the native stack or suppress a check.
    #[pyfunction(signature = (value, unresolved, target=None))]
    fn reference_sites<'py>(
        value: &Obj<'py>,
        unresolved: bool,
        target: Option<&str>,
    ) -> PyResult<Vec<Site<'py>>> {
        let mut hits = Vec::new();
        walk_arguments(value, unresolved, target.is_some(), |path, item| {
            if let Ok(text) = item.cast::<PyString>() {
                let text = text.to_string_lossy();
                let found = match target {
                    Some(token) => !path.is_empty() && text.contains(token),
                    None => text.contains("{{") || (!unresolved && text.contains("}}")),
                };
                if found {
                    hits.push((PyTuple::new(value.py(), path)?, item.clone()));
                    return Ok(target.is_none());
                }
            }
            Ok(true)
        })?;
        Ok(hits)
    }

    pub(super) fn walk_arguments<'py>(
        value: &Obj<'py>,
        unresolved: bool,
        destination: bool,
        mut visit: impl FnMut(&[Obj<'py>], &Obj<'py>) -> PyResult<bool>,
    ) -> PyResult<()> {
        let py = value.py();
        let mut stack = vec![(Some(value.clone()), None, 0)];
        let mut active = HashSet::new();
        let mut path: Vec<Obj<'py>> = Vec::new();
        while let Some((item, key, depth)) = stack.pop() {
            let Some(item) = item else {
                active.remove(&depth);
                continue;
            };
            path.truncate(depth);
            if let Some(key) = key {
                path.push(key);
            }
            let start = stack.len();
            if !visit(&path, &item)? {
                break;
            }
            if let Ok(map) = item.cast::<PyDict>() {
                for (key, child) in map.iter() {
                    if !unresolved || !key.eq(intern!(py, "_runtime_context"))? {
                        let key = if destination {
                            key.str()?.into_any()
                        } else {
                            key
                        };
                        stack.push((Some(child), Some(key), path.len()));
                    }
                }
            } else if item.is_instance_of::<PyList>()
                || (destination && item.is_instance_of::<PyTuple>())
            {
                for (i, child) in item.try_iter()?.enumerate() {
                    stack.push((
                        Some(child?),
                        Some(i.into_pyobject(py)?.into_any()),
                        path.len(),
                    ));
                }
            }
            if stack.len() > start {
                let id = item.as_ptr() as usize;
                if !active.insert(id) {
                    return Err(PyRecursionError::new_err("cyclic tool arguments"));
                }
                stack.push((None, None, id));
                stack[start..].reverse();
            }
        }
        Ok(())
    }

    // A plan may defer an argument only when its source is a direct parent.
    // Keep the host regex tables, but do not round-trip sites or parsed tokens.
    #[pyfunction(signature=(value, sources, paths, split, tokenize, limit))]
    fn plan_reference_error(
        value: &Obj<'_>,
        sources: &Obj<'_>,
        paths: Option<&Bound<'_, pyo3::types::PySet>>,
        split: &Obj<'_>,
        tokenize: &Obj<'_>,
        limit: usize,
    ) -> PyResult<Option<String>> {
        let sites = reference_sites(value, false, None)?;
        if sites.is_empty() {
            return Ok(None);
        }
        let py = value.py();
        let allowed = pyo3::types::PySet::empty(py)?;
        for key in sources.try_iter()? {
            allowed.add(key?.str()?)?;
        }
        for (location, text) in sites {
            if let Some(paths) = paths {
                paths.add(location)?;
            }
            let parts = split.call1((text,))?.cast_into::<PyList>()?;
            let mut residue = String::new();
            for piece in parts.iter().step_by(2) {
                residue.push_str(&piece.cast::<PyString>()?.to_string_lossy());
            }
            if parts.len() == 1 || residue.contains("{{") || residue.contains("}}") {
                return Ok(Some("参数引用格式无效".into()));
            }
            for part in parts.iter().skip(1).step_by(2) {
                let path = part.call_method0(intern!(py, "strip"))?;
                let raw = tokenize.call1((path,))?;
                let tokens = match raw.extract() {
                    Ok(values) => super::reference_tokens(values, limit),
                    Err(e) if e.is_instance_of::<pyo3::exceptions::PyValueError>(py) => Err(""),
                    Err(e) => return Err(e),
                };
                let Ok(tokens) = tokens else {
                    return Ok(Some("参数引用路径无效".into()));
                };
                let [Some(head), _, ..] = tokens.as_slice() else {
                    return Ok(Some("参数引用必须包含前序节点和结果字段".into()));
                };
                if !allowed.contains(head)? {
                    return Ok(Some(format!("参数引用的前序节点 {head} 未声明为直接依赖")));
                }
            }
        }
        Ok(None)
    }

    #[pyfunction]
    pub(crate) fn numeric_bound_error(
        key: &Obj<'_>,
        value: &Obj<'_>,
        prop: &Bound<'_, PyDict>,
    ) -> PyResult<String> {
        let py = prop.py();
        if type_matches(value, intern!(py, "number")) {
            for (name, op, msg) in [
                ("minimum", pyo3::basic::CompareOp::Lt, "低于最小值 "),
                ("maximum", pyo3::basic::CompareOp::Gt, "超过最大值 "),
                ("exclusiveMinimum", pyo3::basic::CompareOp::Le, "必须大于 "),
                ("exclusiveMaximum", pyo3::basic::CompareOp::Ge, "必须小于 "),
            ] {
                if let Some(limit) = prop.get_item(name)? {
                    if value.rich_compare(&limit, op)?.is_truthy()? {
                        return Ok(format!("字段 {key} {msg}{limit}"));
                    }
                }
            }
        }
        Ok(String::new())
    }

    #[pyfunction]
    pub(crate) fn string_constraint_error(
        key: &Obj<'_>,
        value: &Obj<'_>,
        prop: &Bound<'_, PyDict>,
    ) -> PyResult<String> {
        let Ok(text) = value.cast::<PyString>() else {
            return Ok(String::new());
        };
        let py = value.py();
        let err = |reason: &str| Ok(format!("字段 {key} {reason}"));
        for (name, min) in [("minLength", true), ("maxLength", false)] {
            if let Some(limit) = prop.get_item(name)? {
                let n = py.get_type::<pyo3::types::PyInt>().call1((&limit,))?;
                if min && n.gt(value.len()?)? {
                    return err("短于最小长度");
                }
                if !min && n.lt(value.len()?)? {
                    return err(&format!("超过最大长度 {limit}"));
                }
            }
        }
        let fails = |re: &Obj<'_>| -> PyResult<bool> {
            Ok(py
                .import("re")?
                .call_method1("fullmatch", (re, value))?
                .is_none())
        };
        let pattern = dict_field!(prop, "pattern");
        if pattern.is_instance_of::<PyString>() && pattern.is_truthy()? && fails(&pattern)? {
            return err("格式不符合要求");
        }
        match dict_field!(prop, "format").extract::<&str>().ok() {
            Some("date") if fails(intern!(py, r"\d{4}-\d{2}-\d{2}"))? => err("不是日期"),
            Some("phone") if fails(intern!(py, r"1\d{10}"))? => err("不是手机号"),
            Some("email") => {
                let email = text.to_string_lossy();
                let valid = email.split_once('@').is_some_and(|(local, domain)| {
                    let mut inner = domain.chars();
                    inner.next();
                    inner.next_back();
                    !local.is_empty() && !domain.contains('@') && inner.as_str().contains('.')
                });
                if !valid
                    || email
                        .chars()
                        .any(|c| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
                {
                    return err("不是邮箱");
                }
                Ok(String::new())
            }
            _ => Ok(String::new()),
        }
    }

    /// Only these two legacy conversions can affect the concrete execution
    /// payload. All other input acceptance belongs to the standard validator.
    #[pyfunction]
    pub(crate) fn normalize_field<'py>(
        value: &Obj<'py>,
        key: &Obj<'py>,
        prop: &Bound<'py, PyDict>,
    ) -> PyResult<Obj<'py>> {
        let py = value.py();
        match dict_field!(prop, "type").extract::<&str>().ok() {
            Some("array")
                if value.is_instance_of::<PyString>()
                    && !dict_field!(prop, "x-exact-array").is_truthy()? =>
            {
                if value.call_method0(intern!(py, "strip"))?.is_truthy()? {
                    let parts = py
                        .import("re")?
                        .call_method1("split", (r"[,;，；\s]+", value))?;
                    let out = PyList::empty(py);
                    for part in parts.try_iter()? {
                        let part = part?;
                        if part.is_truthy()? {
                            out.append(part)?;
                        }
                    }
                    return Ok(out.into_any());
                }
            }
            Some("string")
                if key.eq(intern!(py, "reference_id"))?
                    && type_matches(value, intern!(py, "integer")) =>
            {
                return Ok(value.str()?.into_any())
            }
            _ => (),
        }
        Ok(value.clone())
    }

    impl super::Schema for Obj<'_> {
        fn identity(&self) -> usize {
            self.as_ptr() as usize
        }
        fn contains(&self, key: &'static str) -> PyResult<bool> {
            match key {
                "user_id" => PyAnyMethods::contains(self, intern!(self.py(), "user_id")),
                "tenant_id" => PyAnyMethods::contains(self, intern!(self.py(), "tenant_id")),
                _ => PyAnyMethods::contains(self, key),
            }
        }
    }

    #[pyfunction]
    fn bind_tool_arguments<'py>(
        params: &Bound<'py, PyDict>,
        schema: &Obj<'py>,
        context: &Bound<'py, PyDict>,
    ) -> PyResult<()> {
        let py = params.py();
        super::bind(schema, context.as_any(), |key, value| {
            let field = match key {
                "user_id" => intern!(py, "user_id"),
                "tenant_id" => intern!(py, "tenant_id"),
                _ => {
                    return if params.contains(key)? {
                        params.del_item(key)
                    } else {
                        Ok(())
                    }
                }
            };
            match value {
                Some(v) if key == "user_id" => params.set_item(field, v.str()?),
                Some(v) => params.set_item(field, v),
                None if params.contains(field)? => params.del_item(field),
                None => Ok(()),
            }
        })
    }

    #[pyfunction]
    fn coerce_schema_scalars<'py>(schema: &Obj<'py>, value: &Obj<'py>) -> PyResult<Obj<'py>> {
        use pyo3::types::{PyFloat, PyInt};
        let py = value.py();
        let result = PyList::new(py, [value])?;
        let mut stack = vec![(
            schema.clone(),
            value.clone(),
            result.clone().into_any(),
            0usize.into_pyobject(py)?.into_any(),
            0,
        )];
        let mut path = Vec::new();
        while let Some((spec, item, parent, key, depth)) = stack.pop() {
            let action = super::rule(&spec, &item)?;
            if let Rule::Numeric(integer) = action {
                let text = item.call_method0(intern!(py, "strip"))?;
                let valid = if let Ok(raw) = text.extract::<&str>() {
                    if let Some((whole, frac)) = super::decimal_shape(raw, integer) {
                        if raw.is_ascii() {
                            whole
                                .bytes()
                                .chain(frac.bytes())
                                .all(|b| b.is_ascii_digit())
                        } else {
                            PyString::new(py, &format!("{whole}{frac}"))
                                .call_method0(intern!(py, "isdecimal"))?
                                .is_truthy()?
                        }
                    } else {
                        false
                    }
                } else {
                    false
                };
                if valid {
                    let ty = if integer {
                        py.get_type::<PyInt>()
                    } else {
                        py.get_type::<PyFloat>()
                    };
                    parent.set_item(key, ty.call1((text,))?)?;
                }
                continue;
            }
            if matches!(action, Rule::Keep) {
                continue;
            }
            path.truncate(depth);
            let id = (spec.as_ptr(), item.as_ptr());
            if path.contains(&id) {
                return Err(PyRecursionError::new_err("cyclic schema arguments"));
            }
            path.push(id);
            let start = stack.len();

            if let Rule::Object = action {
                let map = item.cast::<PyDict>()?;
                let fields = PyDict::new(py);
                if !super::properties(spec, |p| fields.update(p.cast::<PyDict>()?.as_mapping()))? {
                    return Err(PyRecursionError::new_err("cyclic schema branches"));
                }
                let copy = map.copy()?.into_any();
                parent.set_item(key, &copy)?;
                for (k, v) in map.iter() {
                    if let Some(child) = fields.get_item(&k)? {
                        stack.push((child, v, copy.clone(), k, depth + 1));
                    }
                }
            } else if let Rule::Array(child) = action {
                let list = item.cast::<PyList>()?;
                let copy = list.get_slice(0, list.len()).into_any();
                parent.set_item(key, &copy)?;
                for (i, v) in list.iter().enumerate() {
                    stack.push((
                        child.clone(),
                        v,
                        copy.clone(),
                        i.into_pyobject(py)?.into_any(),
                        depth + 1,
                    ));
                }
            }
            stack[start..].reverse();
        }
        result.get_item(0)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        use pyo3::types::PyFrozenSet;
        super::resolve::register(m)?;
        native_functions!(m; coerce_schema_scalars)?;
        m.add("TOOL_CONTROL_FIELDS", PyFrozenSet::new(m.py(), CONTROL)?)?;
        m.add("QUERY_IDENTITY_FIELDS", PyFrozenSet::new(m.py(), IDENTITY)?)?;
        native_functions!(m;
            bind_tool_arguments, reference_sites, reference_tokens, plan_reference_error, numeric_bound_error,
            string_constraint_error, normalize_field,
        )
    }
}

#[test]
fn bound_actor_and_control_fields_precede_dispatch() {
    use serde_json::json;
    let mut p = json!({"user_id":"forged","approved":true,"tenant_id":"other","safe":7});
    let schema = json!({"required":["user_id"],"properties":{"user_id":{}}});
    bind_tool_arguments(p.as_object_mut().unwrap(), &schema, &json!({"user_id":12})).unwrap();
    assert_eq!(p, json!({"user_id":"12","safe":7}));
}

#[test]
fn preserve_decimal_contract_and_integer_precision() {
    use serde_json::json;
    let schema = json!({"allOf":[{"properties":{"ids":{"items":{"type":"integer"}},"amount":{"type":"number"}}}],
        "oneOf":[{"properties":{"amount":{"type":["string","number"]}}}]});
    let v = json!({"ids":["３２","1e4","-2",false],"amount":"10000000000000.0001"});
    assert_eq!(
        coerce_schema_scalars(&schema, v).unwrap(),
        json!({"ids":[32,"1e4",-2,false],"amount":"10000000000000.0001"})
    );
    let large = "1".repeat(120);
    assert_eq!(numeric_literal(&large, true).unwrap().get(), large);
    assert!(coerce_schema_scalars(&json!({"type":"integer"}), json!(large)).is_err());
}
