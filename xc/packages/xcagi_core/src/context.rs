//! Use Codex RawResponseCompletedEvent's single-request usage semantics.
//! TokenUsage::percent_of_context_window_remaining is an estimate, not a receipt.
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
};

type Obj<'py> = Bound<'py, PyAny>;

// Reuse the same keys across every message part and receipt.
macro_rules! field {
    ($obj:expr, $key:literal) => {{
        let py = $obj.py();
        match $obj.cast::<PyDict>() {
            Ok(dict) => dict.get_item(intern!(py, $key))?,
            Err(_) => None,
        }
        .unwrap_or_else(|| py.None().into_bound(py))
    }};
}

fn count<'py>(value: Obj<'py>, minimum: i32) -> PyResult<Obj<'py>> {
    if value.is_exact_instance_of::<PyInt>() && value.ge(minimum)? {
        Ok(value)
    } else {
        Ok(value.py().None().into_bound(value.py()))
    }
}

fn plain(body: &Obj<'_>) -> PyResult<bool> {
    let py = body.py();
    if field!(body, "tools").is_truthy()?
        || field!(body, "prompt").is_truthy()?
        || field!(body, "previous_response_id").is_truthy()?
    {
        return Ok(false);
    }
    let input = field!(body, "input");
    let Ok(messages) = input.cast::<PyList>() else {
        return Ok(input.is_instance_of::<PyString>());
    };
    for message in messages.iter() {
        let Ok(object) = message.cast::<PyDict>() else {
            return Ok(false);
        };
        if let Some(kind) = object.get_item(intern!(py, "type"))? {
            if !kind.eq(intern!(py, "message"))? {
                return Ok(false);
            }
        }
        let content = field!(message, "content");
        if content.is_instance_of::<PyString>() {
            continue;
        }
        let Some(parts) = content.cast::<PyList>().ok().filter(|p| !p.is_empty()) else {
            return Ok(false);
        };
        for part in parts.iter() {
            let kind = field!(part, "type");
            if !(kind.eq(intern!(py, "input_text"))? || kind.eq(intern!(py, "output_text"))?)
                || !field!(part, "text").is_instance_of::<PyString>()
            {
                return Ok(false);
            }
        }
    }
    Ok(!messages.is_empty())
}

#[pyfunction]
fn frozen_context_fields<'py>(
    route_id: &Obj<'py>,
    window: &Obj<'py>,
    metadata: &Obj<'py>,
    body: &Obj<'py>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = metadata.py();
    let config = field!(metadata, "_native_context_config");
    let generation = field!(metadata, "generation");
    let bound = field!(config, "generation");
    let size = field!(config, "window");
    let compact = count(field!(config, "compact_at"), 1)?;
    let valid = field!(config, "route_identity").eq(route_id)?
        && generation.is_exact_instance_of::<PyInt>()
        && bound.is_exact_instance_of::<PyInt>()
        && bound.eq(generation)?
        && size.is_exact_instance_of::<PyInt>()
        && size.eq(window)?
        && !compact.is_none()
        && compact.lt(window)?;
    let out = PyDict::new(py);
    out.set_item(intern!(py, "_context_window"), window)?;
    out.set_item(intern!(py, "_context_compact_at"), valid.then_some(compact))?;
    let kind = if plain(body)? {
        "text"
    } else {
        "mixed_or_unknown"
    };
    out.set_item(intern!(py, "_context_input_kind"), kind)?;
    Ok(out)
}

#[pyfunction]
fn request_context_capacity<'py>(
    request_id: &Obj<'py>,
    request: &Obj<'py>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = request.py();
    let raw = field!(request, "route_identity");
    let route = raw
        .extract::<&str>()
        .ok()
        .filter(|id| crate::digest_text(id));
    let window = if route.is_some() {
        count(field!(request, "_context_window"), 1)?
    } else {
        py.None().into_bound(py)
    };
    let compact = count(field!(request, "_context_compact_at"), 1)?;
    let valid = !window.is_none() && !compact.is_none() && compact.lt(&window)?;
    let usage = field!(request, "usage");
    let receipt = field!(request, "_context_input_receipt");
    let current = count(field!(receipt, "count"), 0)?;
    let observed = field!(receipt, "observed_at");
    let attempt = count(field!(request, "attempt"), 1)?;
    let kind = field!(request, "gateway_kind");
    let verified = PyBool::new(py, true);
    let basis = field!(receipt, "basis");
    let completed = count(field!(usage, "completion_tokens"), 0)?;
    let total = count(field!(usage, "total_tokens"), 0)?;
    let measured = route.is_some()
        && !attempt.is_none()
        && request_id.is_instance_of::<PyString>()
        && request_id.call_method0("strip")?.is_truthy()?
        && field!(request, "state").eq("completed")?
        && field!(request, "model_identity_verified").is(verified)
        && (kind.eq("responses")?
            || (kind.eq("market")? || kind.eq("litellm")?)
                && field!(request, "gateway_attempts_verified").is(verified))
        && basis.eq("responses.usage.input_tokens")?
        && !current.is_none()
        && current.eq(count(field!(usage, "prompt_tokens"), 0)?)?
        && !completed.is_none()
        && !total.is_none()
        && total.ge(current.add(completed)?)?
        && (observed.is_exact_instance_of::<PyInt>() || observed.is_exact_instance_of::<PyFloat>())
        && observed.gt(0)?
        && observed.lt(253_402_300_800i64)?;
    // Use arbitrary precision integer division and Python's six-place rounding.
    let ratio = if measured
        && !window.is_none()
        && current.le(&window)?
        && field!(request, "_context_input_kind").eq("text")?
    {
        Some(current.div(&window)?.call_method1("__round__", (6,))?)
    } else {
        None
    };
    let out = PyDict::new(py);
    out.set_item(intern!(py, "scope"), "last_execution_request")?;
    out.set_item(intern!(py, "unit"), "tokens")?;
    out.set_item(intern!(py, "request_id"), request_id)?;
    out.set_item(intern!(py, "attempt"), attempt)?;
    out.set_item(intern!(py, "route_identity"), route)?;
    out.set_item(intern!(py, "window_capacity"), window)?;
    out.set_item(intern!(py, "auto_compact_at"), valid.then_some(compact))?;
    out.set_item(intern!(py, "recent_input"), measured.then_some(current))?;
    out.set_item(intern!(py, "recent_input_ratio"), ratio)?;
    out.set_item(intern!(py, "usage_basis"), measured.then_some(basis))?;
    out.set_item(intern!(py, "observed_at"), measured.then_some(observed))?;
    out.set_item(
        intern!(py, "status"),
        if measured { "observed" } else { "unknown" },
    )?;
    out.set_item(intern!(py, "current_remaining"), py.None())?;
    Ok(out)
}

// Adapt Codex ResponseCompletedUsage to XCAGI's alternate field names.
// Keep integer precision and distinguish an absent measurement from a real zero.
#[pyfunction]
fn response_usage<'py>(response: &Obj<'py>) -> PyResult<Option<Bound<'py, PyDict>>> {
    let py = response.py();
    let usage = field!(response, "usage");
    macro_rules! tokens {
        ($name:literal, $alias:literal) => {{
            let mut value = field!(usage, $name);
            if value.is_none() {
                value = field!(usage, $alias);
            }
            count(value, 0)?
        }};
    }
    let prompt = tokens!("input_tokens", "prompt_tokens");
    let output = tokens!("output_tokens", "completion_tokens");
    if prompt.is_none() || output.is_none() {
        return Ok(None);
    }
    let sum = prompt.add(&output)?;
    let total = field!(usage, "total_tokens");
    let total = if total.is_none() {
        sum
    } else if total.is_exact_instance_of::<PyInt>() && total.ge(sum)? {
        total
    } else {
        return Ok(None);
    };
    let out = PyDict::new(py);
    out.set_item(intern!(py, "prompt_tokens"), prompt)?;
    out.set_item(intern!(py, "completion_tokens"), output)?;
    out.set_item(intern!(py, "total_tokens"), total)?;
    Ok(Some(out))
}

// Codex associates a clarification with pending input on the same turn.
// XCAGI additionally retains business fields and distinguishes topic changes.
const SPECIAL: [&str; 5] = ["greeting", "goodbye", "help", "confirmation", "negation"];
const LOW: [&str; 5] = [
    "products",
    "customers",
    "shipments",
    "materials",
    "template_query",
];
const HIGH: [&str; 4] = [
    "shipment_generate",
    "wechat_send",
    "print_label",
    "price_list",
];

#[pyfunction]
fn pending_adoption<'py>(
    next: Option<&str>,
    pending: &Obj<'py>,
    reasons: &Obj<'py>,
) -> PyResult<(bool, Obj<'py>, Obj<'py>)> {
    let py = pending.py();
    let (adopt, reason) = if pending.is_none() {
        (true, intern!(py, "NEW_TASK"))
    } else if next.is_some_and(|i| SPECIAL.contains(&i)) {
        (false, intern!(py, "SPECIAL_INTENT_PRESERVED"))
    } else {
        let intent = pending.getattr(intern!(py, "intent"))?;
        let previous = intent.extract::<Option<&str>>()?;
        if previous == next {
            (true, intern!(py, "MERGE_SLOTS"))
        } else if pending.getattr(intern!(py, "turn_count"))?.ge(3)? {
            (true, intern!(py, "SWITCH_REQUESTED"))
        } else if previous.is_some_and(|i| LOW.contains(&i))
            && next.is_some_and(|i| HIGH.contains(&i))
        {
            (true, intern!(py, "LOW_PRIORITY_SWITCH"))
        } else {
            (false, intern!(py, "INTENT_PRESERVED"))
        }
    };
    Ok((adopt, reasons.getattr(reason)?, pending.clone()))
}

fn slot_spec(intent: &str) -> &'static [(&'static str, &'static str)] {
    match intent {
        "shipment_generate" => &[
            ("unit_name", "请问要发货给哪个客户呢？"),
            ("model_number", "编号是多少呢？"),
            ("tin_spec", "规格是多少呢？"),
            ("quantity_tins", "这次需要多少桶呢？"),
        ],
        "product_query" | "customer_query" => &[("keyword", "请问要搜索什么关键词？")],
        "customer_supplement" => &[("field_name", ""), ("field_value", "")],
        "print_label" | "wechat_send" => &[("unit_name", "")],
        "price_list" => &[("customer_name", "")],
        _ => &[],
    }
}

#[pyfunction]
#[pyo3(signature = (intent, slots=None))]
fn intent_slots<'py>(
    py: Python<'py>,
    intent: Option<&str>,
    slots: Option<&Bound<'py, PyDict>>,
) -> PyResult<Bound<'py, PyList>> {
    let missing = PyList::empty(py);
    for &(key, _) in slot_spec(intent.unwrap_or_default()) {
        if let Some(values) = slots {
            if let Some(value) = values.get_item(key)? {
                if value.is_truthy()? {
                    continue;
                }
            }
        }
        missing.append(key)?;
    }
    Ok(missing)
}

#[pyfunction]
fn intent_question(intent: Option<&str>, slot: &str) -> String {
    slot_spec(intent.unwrap_or_default())
        .iter()
        .find(|(name, text)| *name == slot && !text.is_empty())
        .map_or_else(
            || format!("请问{slot}是多少呢？"),
            |(_, text)| text.to_string(),
        )
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use pyo3::types::PyFrozenSet;
    m.add("SPECIAL_INTENTS", PyFrozenSet::new(m.py(), SPECIAL)?)?;
    m.add("LOW_PRIORITY_INTENTS", PyFrozenSet::new(m.py(), LOW)?)?;
    m.add("HIGH_PRIORITY_INTENTS", PyFrozenSet::new(m.py(), HIGH)?)?;
    m.add_function(wrap_pyfunction!(pending_adoption, m)?)?;
    m.add_function(wrap_pyfunction!(intent_slots, m)?)?;
    m.add_function(wrap_pyfunction!(intent_question, m)?)?;
    m.add_function(wrap_pyfunction!(response_usage, m)?)?;
    m.add_function(wrap_pyfunction!(frozen_context_fields, m)?)?;
    m.add_function(wrap_pyfunction!(request_context_capacity, m)?)
}
