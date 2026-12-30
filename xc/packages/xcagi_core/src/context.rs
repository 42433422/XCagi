//! Codex RawResponseCompletedEvent records one physical response. A history
//! estimate is not an observation of today's remaining context.
use serde_json::Value;
use std::convert::Infallible;

#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
};
#[cfg(feature = "python")]
type Obj<'py> = Bound<'py, PyAny>;

/// Borrow the original JSON or Python tree. Absent keys remain distinct
/// from explicit nulls for APIs with legacy defaults.
pub trait View: Clone {
    type Error;
    fn get(&self, key: &'static str) -> Result<Option<Self>, Self::Error>;
    #[inline(always)]
    fn field(&self, key: &'static str) -> Result<Self, Self::Error> {
        Ok(self.get(key)?.unwrap_or_else(|| self.null()))
    }
    fn null(&self) -> Self;
    fn is_null(&self) -> bool;
    fn is_object(&self) -> bool;
    fn is_list(&self) -> bool;
    fn numeric_scalar(&self) -> bool;
    fn is_string(&self) -> bool;
    fn string(&self) -> Option<&str>;
    fn truthy(&self) -> Result<bool, Self::Error>;
    fn is_true(&self) -> bool;
    fn same(&self, other: &Self) -> Result<bool, Self::Error>;
    fn equals(&self, text: &'static str) -> Result<bool, Self::Error>;
    fn list(&self) -> Option<impl ExactSizeIterator<Item = Self>>;
    fn first(&self) -> Result<Option<Self>, Self::Error> {
        Ok(self.list().and_then(|mut rows| rows.next()))
    }
    fn any(
        &self,
        mut check: impl FnMut(Self) -> Result<bool, Self::Error>,
    ) -> Result<bool, Self::Error> {
        for item in self.list().into_iter().flatten() {
            if check(item)? {
                return Ok(true);
            }
        }
        Ok(false)
    }
    fn every(
        &self,
        mut check: impl FnMut(Self) -> Result<bool, Self::Error>,
    ) -> Result<bool, Self::Error> {
        let mut seen = false;
        let invalid = self.any(|item| {
            seen = true;
            Ok(!check(item)?)
        })?;
        Ok(seen && !invalid)
    }
    fn visit_children(&self, visit: impl FnMut(Self));
    fn push_children(&self, stack: &mut Vec<Self>) {
        self.visit_children(|child| stack.push(child));
    }
}

impl View for &Value {
    type Error = Infallible;
    fn get(&self, key: &'static str) -> Result<Option<Self>, Infallible> {
        Ok(Value::get(self, key))
    }
    fn null(&self) -> Self {
        &Value::Null
    }
    fn is_null(&self) -> bool {
        Value::is_null(self)
    }
    fn is_list(&self) -> bool {
        self.is_array()
    }
    fn is_object(&self) -> bool {
        Value::is_object(self)
    }
    fn numeric_scalar(&self) -> bool {
        self.is_number() || self.is_boolean()
    }
    fn is_string(&self) -> bool {
        Value::is_string(self)
    }
    fn string(&self) -> Option<&str> {
        self.as_str()
    }
    fn truthy(&self) -> Result<bool, Infallible> {
        Ok(match self {
            Value::Null => false,
            Value::Bool(v) => *v,
            Value::Number(v) => v.as_f64() != Some(0.0),
            Value::String(v) => !v.is_empty(),
            Value::Array(v) => !v.is_empty(),
            Value::Object(v) => !v.is_empty(),
        })
    }
    fn is_true(&self) -> bool {
        self.as_bool() == Some(true)
    }
    fn same(&self, other: &Self) -> Result<bool, Infallible> {
        Ok(self == other)
    }
    fn equals(&self, text: &'static str) -> Result<bool, Infallible> {
        Ok(self.as_str() == Some(text))
    }
    fn list(&self) -> Option<impl ExactSizeIterator<Item = Self>> {
        self.as_array().map(|items| items.iter())
    }
    fn visit_children(&self, visit: impl FnMut(Self)) {
        match self {
            Value::Array(v) => v.iter().for_each(visit),
            Value::Object(v) => v.values().for_each(visit),
            _ => {}
        }
    }
}

// Avoid creating Python strings for every field of every message part.
// Every intern! site has one compile-time literal. Dynamic keys bypass the cache.
#[cfg(feature = "python")]
macro_rules! cached {
    ($obj:expr, $method:ident, $name:expr; $($key:ident)+) => {
        match $name {
            $(stringify!($key)=>$obj.$method(intern!($obj.py(),stringify!($key))),)+
            _=>$obj.$method($name)
        }
    }
}

#[cfg(feature = "python")]
impl View for Obj<'_> {
    type Error = PyErr;
    #[inline(always)]
    fn get(&self, key: &'static str) -> PyResult<Option<Self>> {
        let Ok(obj) = self.cast::<PyDict>() else {
            return Ok(None);
        };
        cached!(obj, get_item, key;
            customer_name customer_names contact_phone missing_names unit_name is_active unique_active_names
            customer_id product_id material_id order_id record_id request_no order_number
            document_id doc_name created updated deleted deleted_documents deleted_chunks
            deleted_templates deleted_memories skipped_templates total row_count numeric_summary total_amount
            sum
            target_node_id clarification question equals missing_fields field key previous enterprise_outcome_recovery enterprise_cognition
            fingerprint hierarchy_parent_node_id narrowed_allowed_actions draft_scope context_keys committed
            compensation_pending_node_ids plan plan_revision history base_version version
            attempts attempt_id progress_digest proposal_digest limits max_attempts max_without_progress base_fingerprint
            nodes metadata superseded_step_ids business_receipts result_manifest sources
            code check_id business_fact_verified schema_sha256 completion_scope business_effect_verified
            business_execution_verified surface_acceptance assertion current_state_verified verification_scope frozen_at
            effect_request_id observations_sha256 contract_sha256 before_snapshot_sha256 snapshot_sha256 valid_rows_only
            accept_suggested resume_params management_skill_id sequence event_id outcome
            expected_sha256 assertion_sha256 observed_sha256 expected steps downloads
            url size_bytes selector ref url_contains check
            request_id structuredContent structured_content content_blocks result_type resultType
            event_type
            repair_source_node_ids hierarchy_plan_version goal_node_id child_task_id definitive_failure
            artifacts subtask_contract parent_run_id parent_task_id task_context
            admin_employee_id
            level minimum_level confidence waiting_input approval_decision decision
            approval_timeout approval_status state_dimensions approval_receipt params_sha256 runtime_goal_verification_task
            runtime_goal_verification method item_id item_type receipt_digest native_status
            observation_source server native_error_kind
            checks artifact_id sha256 draft_sha256 evidence child_results calls child_run_id xiaox_result reply_completed
            candidate_id policy_version strategy_digest basis_digest
            threadId turnId itemId item turn id status type content text input tools prompt
            previous_response_id usage prompt_tokens completion_tokens input_tokens output_tokens
            total_tokens _native_context_config generation window compact_at route_identity
            _context_window _context_compact_at attempt _context_input_receipt observed_at basis
            gateway_kind count state model_identity_verified gateway_attempts_verified
            _context_input_kind reconciliation_required requires_reconciliation outcome_unknown
            requires_token pending_approval needs_user_input execution_accepted accepted
            verification protocol execution_state result output data payload final_output
            business_result chat_payload execution outputs node_outputs handlers tool_records
            legacy_tool_records _tool_records handler read_only ok side_effects run_id agent_run_id
            runtime business_completed error_code error validation_scope assignment_protocol
            business_success retryable verified receipt error_type exception_type failure_kind failure_stage
            counts listed standard summary purchased_accounts completed pending_install enterprise_customers
            properties required user_id tenant_id items allOf anyOf oneOf
            success purpose verification_job_id verification_input_digest verification_version
            verification_response verification_response_digest verification_batch_id job_id
            input_digest inventory_job_id inventory_phase cost_units reconciled_response report_digest
            verifier_version goal_digest evidence_digest response_digest hierarchy_digest call_id
            xiaox_runtime runtime_type coordinator_active expires_at non_retryable trace_mode control recovery
            conversation encrypted_content encrypted_function_args file_id container_id approval_request_id
            namespace name arguments parent sampling scope index tool_id tool action params depends_on
            compensation_results compensation_failure compensated_node_ids node_id step_id
            runtime_context task source employee_id task_id plan_id verification_contract
            cron_occurrence scheduled_for idempotency_key management_cron_dispatch task_request_fingerprint
            verification_output_sha256 _actor_authorization _mod_authorization _credential_authorization
            mod_id active_mod_id session_id conversation_id _conversation_revision
            schema codex_version failover_policy upstream_vendor response_model max_model_calls
            max_request_bytes route_token config_revision key_source model_capabilities
            context_window max_output_tokens host_identity git_sha system machine pending_request_id
            receipt_timeout_released model_attempted automatic_receipt_retry_used role tool_calls
            function_call tool_call_id errors reason failed pending backlog blocked scope_issues
            blocked_missing_routing_decision blocked_independent_result_unavailable source_error
            thread_id turn_id host_attempt callId dispatch
            executed may_have_executed steps_completed rgb tolerance
            created_at execution_receipt_verified contract_checked snapshot_id include_controls
            recovery_learning evaluation branches condition next replacements output_sources
            root_run_id task_title title task_attempt workspace workspace_id worktree_path workspace_path cwd isolation workspace_isolation client_request_id
            verification_recovery next_attempt_at lease_until reason_code para_ack_checked
        )
    }
    fn null(&self) -> Self {
        self.py().None().into_bound(self.py())
    }
    fn is_null(&self) -> bool {
        self.is_none()
    }
    fn is_list(&self) -> bool {
        self.is_instance_of::<PyList>()
    }
    fn is_object(&self) -> bool {
        self.is_instance_of::<PyDict>()
    }
    fn numeric_scalar(&self) -> bool {
        self.is_instance_of::<PyInt>() || self.is_instance_of::<PyFloat>()
    }
    fn is_string(&self) -> bool {
        self.is_instance_of::<PyString>()
    }
    fn string(&self) -> Option<&str> {
        self.extract().ok()
    }
    fn truthy(&self) -> PyResult<bool> {
        self.is_truthy()
    }
    fn is_true(&self) -> bool {
        self.is(PyBool::new(self.py(), true))
    }
    fn same(&self, other: &Self) -> PyResult<bool> {
        self.eq(other)
    }
    #[inline(always)]
    fn equals(&self, text: &'static str) -> PyResult<bool> {
        if text == crate::lifecycle::PROTOCOL {
            return self.eq(intern!(self.py(), crate::lifecycle::PROTOCOL));
        }
        cached!(self, eq, text;
            clarify ask answer_confirmed specialized reserved
            errors description goal_coverage overview dispatch worker_execution_failed
            market_admin_catalog standard_delivery_accounts
            waiting_user rejected expired unknown pending running
            cancelled failed needs_work not_required verified delivered
            native_snapshot
            input_text output_text message completed responses market litellm text
            user assistant tool function error stalled stopped stopping blocked
            device_binding_required
        )
    }
    fn list(&self) -> Option<impl ExactSizeIterator<Item = Self>> {
        self.cast::<PyList>().ok().map(|items| items.iter())
    }
    fn visit_children(&self, visit: impl FnMut(Self)) {
        if let Ok(values) = self.cast::<PyDict>() {
            values.iter().map(|(_, v)| v).for_each(visit)
        } else if let Ok(list) = self.cast::<PyList>() {
            list.iter().for_each(visit)
        }
    }
}
use std::cmp::Ordering::{self, Equal, Greater, Less};

/// Host counts can exceed machine width. Use the original numeric type for
/// validation, addition, comparison and the final six-decimal projection.
pub trait Meter: View {
    type Count;
    fn integer(&self) -> bool;
    fn constant(&self, n: u64) -> Self::Count;
    fn bounded(&self, maximum: usize) -> Option<usize>;
    fn nonblank(&self) -> Result<bool, Self::Error>;
    fn count(self, minimum: u64) -> Result<Option<Self::Count>, Self::Error>;
    fn timestamp(&self) -> Result<bool, Self::Error>;
    fn sum(a: &Self::Count, b: &Self::Count) -> Result<Option<Self::Count>, Self::Error>;
    fn compare(a: &Self::Count, b: &Self::Count) -> Result<Ordering, Self::Error>;
    fn ratio(a: &Self::Count, b: &Self::Count) -> Result<f64, Self::Error>;
}

const END_OF_TIME: u64 = 253_402_300_800;

impl Meter for &Value {
    type Count = u64;
    fn constant(&self, n: u64) -> u64 {
        n
    }
    fn bounded(&self, maximum: usize) -> Option<usize> {
        self.as_u64()
            .and_then(|v| usize::try_from(v).ok())
            .filter(|n| *n <= maximum)
    }
    fn nonblank(&self) -> Result<bool, Self::Error> {
        Ok(self.string().is_some_and(|s| {
            s.chars()
                .any(|c| !c.is_whitespace() && !matches!(c, '\u{1c}'..='\u{1f}'))
        }))
    }
    fn integer(&self) -> bool {
        self.is_i64() || self.is_u64()
    }
    fn count(self, min: u64) -> Result<Option<u64>, Infallible> {
        Ok(self.as_u64().filter(|n| *n >= min))
    }
    fn timestamp(&self) -> Result<bool, Infallible> {
        Ok(self
            .as_f64()
            .is_some_and(|t| t > 0.0 && t < END_OF_TIME as f64))
    }
    fn sum(a: &u64, b: &u64) -> Result<Option<u64>, Infallible> {
        Ok(a.checked_add(*b))
    }
    fn compare(a: &u64, b: &u64) -> Result<Ordering, Infallible> {
        Ok(a.cmp(b))
    }
    fn ratio(a: &u64, b: &u64) -> Result<f64, Infallible> {
        let value = *a as f64 / *b as f64;
        Ok(format!("{value:.6}")
            .parse()
            .expect("formatted finite ratio"))
    }
}

#[cfg(feature = "python")]
impl Meter for Obj<'_> {
    type Count = Self;
    fn constant(&self, n: u64) -> Self {
        n.into_pyobject(self.py()).unwrap().into_any()
    }
    fn bounded(&self, maximum: usize) -> Option<usize> {
        if !self.integer() {
            return None;
        }
        self.extract::<usize>().ok().filter(|n| *n <= maximum)
    }
    fn nonblank(&self) -> Result<bool, Self::Error> {
        Ok(self.is_string()
            && self
                .call_method0(intern!(self.py(), "strip"))?
                .is_truthy()?)
    }
    fn integer(&self) -> bool {
        self.is_exact_instance_of::<PyInt>()
    }
    fn count(self, min: u64) -> PyResult<Option<Self>> {
        Ok((self.integer() && self.ge(min)?).then_some(self))
    }
    fn timestamp(&self) -> PyResult<bool> {
        Ok((self.integer() || self.is_exact_instance_of::<PyFloat>())
            && self.gt(0)?
            && self.lt(END_OF_TIME)?)
    }
    fn sum(a: &Self, b: &Self) -> PyResult<Option<Self>> {
        a.add(b).map(Some)
    }
    fn compare(a: &Self, b: &Self) -> PyResult<Ordering> {
        a.compare(b)
    }
    fn ratio(a: &Self, b: &Self) -> PyResult<f64> {
        a.div(b)?
            .call_method1(intern!(a.py(), "__round__"), (6,))?
            .extract()
    }
}

fn plain<V: View>(body: &V) -> Result<bool, V::Error> {
    for field in ["tools", "prompt", "previous_response_id"] {
        if body.field(field)?.truthy()? {
            return Ok(false);
        }
    }
    let input = body.field("input")?;
    Ok(input.is_string()
        || input.every(|message| {
            if let Some(kind) = message.get("type")? {
                if !kind.equals("message")? {
                    return Ok(false);
                }
            }
            let content = message.field("content")?;
            Ok(content.is_string()
                || content.every(|part| {
                    let kind = part.field("type")?;
                    Ok((kind.equals("input_text")? || kind.equals("output_text")?)
                        && part.field("text")?.is_string())
                })?)
        })?)
}

fn threshold<V: Meter>(window: Option<&V::Count>, value: V) -> Result<Option<V::Count>, V::Error> {
    if let (Some(size), Some(at)) = (window, value.count(1)?) {
        if V::compare(&at, size)? == Less {
            return Ok(Some(at));
        }
    }
    Ok(None)
}

pub struct Frozen<V, N> {
    pub _context_window: V,
    pub _context_compact_at: Option<N>,
    pub _context_input_kind: &'static str,
}

pub fn frozen_context_fields<V: Meter>(
    route_id: V,
    window: V,
    metadata: V,
    body: V,
) -> Result<Frozen<V, V::Count>, V::Error> {
    let config = metadata.field("_native_context_config")?;
    let generation = metadata.field("generation")?;
    let bound = config.field("generation")?;
    let size = config.field("window")?;
    let valid = config.field("route_identity")?.same(&route_id)?
        && generation.integer()
        && bound.integer()
        && bound.same(&generation)?
        && size.integer()
        && size.same(&window)?;
    let compact = if valid {
        threshold::<V>(size.count(1)?.as_ref(), config.field("compact_at")?)?
    } else {
        None
    };
    Ok(Frozen {
        _context_window: window,
        _context_compact_at: compact,
        _context_input_kind: if plain(&body)? {
            "text"
        } else {
            "mixed_or_unknown"
        },
    })
}

pub struct Usage<N> {
    pub prompt_tokens: N,
    pub completion_tokens: N,
    pub total_tokens: N,
}

fn usage<V: Meter>(row: &V, aliases: bool) -> Result<Option<Usage<V::Count>>, V::Error> {
    let read = |key, alias| {
        if aliases {
            let value = row.field(alias)?;
            if !value.is_null() {
                return value.count(0);
            }
        }
        row.field(key)?.count(0)
    };
    let Some(input) = read("prompt_tokens", "input_tokens")? else {
        return Ok(None);
    };
    let Some(output) = read("completion_tokens", "output_tokens")? else {
        return Ok(None);
    };
    let Some(sum) = V::sum(&input, &output)? else {
        return Ok(None);
    };
    let total = row.field("total_tokens")?;
    let total = if aliases && total.is_null() {
        sum
    } else {
        let Some(total) = total.count(0)? else {
            return Ok(None);
        };
        if V::compare(&total, &sum)? == Less {
            return Ok(None);
        }
        total
    };
    Ok(Some(Usage {
        prompt_tokens: input,
        completion_tokens: output,
        total_tokens: total,
    }))
}

pub fn response_usage<V: Meter>(response: V) -> Result<Option<Usage<V::Count>>, V::Error> {
    usage(&response.field("usage")?, true)
}

pub struct Capacity<V, N> {
    pub scope: &'static str,
    pub unit: &'static str,
    pub request_id: V,
    pub attempt: Option<N>,
    pub route_identity: Option<V>,
    pub window_capacity: Option<N>,
    pub auto_compact_at: Option<N>,
    pub recent_input: Option<N>,
    pub recent_input_ratio: Option<f64>,
    pub usage_basis: Option<V>,
    pub observed_at: Option<V>,
    pub status: &'static str,
    pub current_remaining: Option<N>,
}

pub fn request_context_capacity<V: Meter>(
    request_id: V,
    request: V,
) -> Result<Capacity<V, V::Count>, V::Error> {
    let raw = request.field("route_identity")?;
    let route = raw.string().is_some_and(crate::digest_text).then_some(raw);
    let window = if route.is_some() {
        request.field("_context_window")?.count(1)?
    } else {
        None
    };
    let compact = threshold::<V>(window.as_ref(), request.field("_context_compact_at")?)?;
    let attempt = request.field("attempt")?.count(1)?;
    let receipt = request.field("_context_input_receipt")?;
    let observed = receipt.field("observed_at")?;
    let basis = receipt.field("basis")?;
    let current = receipt.field("count")?.count(0)?;
    let measured = route.is_some()
        && attempt.is_some()
        && request_id.nonblank()?
        && request.field("state")?.equals("completed")?
        && request.field("model_identity_verified")?.is_true()
        && crate::provider::observed_attempt(&request)?
        && basis.equals("responses.usage.input_tokens")?
        && matches!((&current,usage(&request.field("usage")?,false)?),(Some(n),Some(u)) if V::compare(n,&u.prompt_tokens)? == Equal)
        && observed.timestamp()?;
    let current = current.filter(|_| measured);
    let ratio = match (&current, &window) {
        (Some(n), Some(w))
            if V::compare(n, w)? != Greater
                && request.field("_context_input_kind")?.equals("text")? =>
        {
            Some(V::ratio(n, w)?)
        }
        _ => None,
    };
    Ok(Capacity {
        scope: "last_execution_request",
        unit: "tokens",
        request_id,
        attempt,
        route_identity: route,
        window_capacity: window,
        auto_compact_at: compact,
        recent_input: current,
        recent_input_ratio: ratio,
        usage_basis: measured.then_some(basis),
        observed_at: measured.then_some(observed),
        status: if measured { "observed" } else { "unknown" },
        current_remaining: None,
    })
}
// Codex associates a clarification with pending input on the same turn.
// XCAGI additionally retains business fields and distinguishes topic changes.
pub const SPECIAL: [&str; 5] = ["greeting", "goodbye", "help", "confirmation", "negation"];
pub const LOW: [&str; 5] = [
    "products",
    "customers",
    "shipments",
    "materials",
    "template_query",
];
pub const HIGH: [&str; 4] = [
    "shipment_generate",
    "wechat_send",
    "print_label",
    "price_list",
];

pub fn slot_spec(intent: &str) -> &'static [(&'static str, &'static str)] {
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

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn intent_question(intent: Option<&str>, slot: &str) -> String {
    slot_spec(intent.unwrap_or_default())
        .iter()
        .find(|(name, text)| *name == slot && !text.is_empty())
        .map_or_else(
            || format!("请问{slot}是多少呢？"),
            |(_, text)| text.to_string(),
        )
}

/// Resolve lazily. A special intent never reads pending slots, and a
/// continuation of the same intent never reads the switch counter.
pub fn pending_adoption<E, S: AsRef<str>>(
    next: Option<&str>,
    pending: bool,
    previous: impl FnOnce() -> Result<Option<S>, E>,
    switch: impl FnOnce() -> Result<bool, E>,
) -> Result<(bool, &'static str), E> {
    if !pending {
        return Ok((true, "NEW_TASK"));
    }
    if next.is_some_and(|i| SPECIAL.contains(&i)) {
        return Ok((false, "SPECIAL_INTENT_PRESERVED"));
    }
    let old = previous()?;
    let previous = old.as_ref().map(AsRef::as_ref);
    Ok(if previous == next {
        (true, "MERGE_SLOTS")
    } else if switch()? {
        (true, "SWITCH_REQUESTED")
    } else if previous.is_some_and(|i| LOW.contains(&i)) && next.is_some_and(|i| HIGH.contains(&i))
    {
        (true, "LOW_PRIORITY_SWITCH")
    } else {
        (false, "INTENT_PRESERVED")
    })
}

pub fn intent_slots<E>(
    intent: Option<&str>,
    mut present: impl FnMut(&str) -> Result<bool, E>,
) -> Result<Vec<&'static str>, E> {
    let mut missing = Vec::new();
    for &(key, _) in slot_spec(intent.unwrap_or_default()) {
        if !present(key)? {
            missing.push(key);
        }
    }
    Ok(missing)
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{intent_question, Obj, HIGH, LOW, SPECIAL};
    use pyo3::{intern, prelude::*, types::PyDict};
    // Reuse projected dictionary keys across receipts as well.
    macro_rules! project {
        ($py:expr, $value:ident, $($field:ident),+) => {{
            let out=PyDict::new($py);
            $(out.set_item(intern!($py,stringify!($field)),$value.$field)?;)+
            out
        }};
    }
    #[pyfunction]
    fn frozen_context_fields<'py>(
        route_id: Obj<'py>,
        window: Obj<'py>,
        metadata: Obj<'py>,
        body: Obj<'py>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let py = body.py();
        let result = super::frozen_context_fields(route_id, window, metadata, body)?;
        Ok(project!(
            py,
            result,
            _context_window,
            _context_compact_at,
            _context_input_kind
        ))
    }
    #[pyfunction]
    fn valid_model_usage(row: &Obj<'_>) -> PyResult<bool> {
        Ok(super::usage(row, false)?.is_some())
    }

    // Codex ResponseEvent::Completed binds usage to one response. Our market
    // also attests the route and original request before recording a charge.
    #[pyfunction]
    fn platform_receipt_error(
        proof: &Obj<'_>,
        expected: &Bound<'_, PyDict>,
        usage: &Obj<'_>,
        probe: bool,
    ) -> PyResult<Option<&'static str>> {
        use crate::verification::{child, flag, nonempty, text};
        use pyo3::types::PyInt;
        const MISMATCH: &str = "Platform settlement does not match the authorized request";
        const COUNT: &str = "Platform settlement usage does not match the response";
        let Ok(row) = proof.cast::<PyDict>() else {
            return Ok(Some(MISMATCH));
        };
        for (key, value) in expected.iter() {
            if row.get_item(key)?.map_or(Ok(true), |v| v.ne(value))? {
                return Ok(Some(MISMATCH));
            }
        }
        if probe {
            if dict_field!(row, "usage").ne(usage)? {
                return Ok(Some(COUNT));
            }
        } else {
            let Some(raw) = child(row, "usage")? else {
                return Ok(Some(COUNT));
            };
            for (name, field) in [
                ("input_tokens", "prompt_tokens"),
                ("output_tokens", "completion_tokens"),
                ("total_tokens", "total_tokens"),
            ] {
                let Some(n) = raw.get_item(name)? else {
                    return Ok(Some(COUNT));
                };
                if !n.is_exact_instance_of::<PyInt>() || n.ne(usage.get_item(field)?)? {
                    return Ok(Some(COUNT));
                }
            }
        }
        let byok = matches!(
            dict_field!(row, "key_source").extract::<&str>(),
            Ok("byok" | "user" | "user_override")
        );
        let billed = flag(row, "billed", true)?;
        let complete = text(row, "billing_status", if byok { "byok" } else { "settled" })?
            && (if billed {
                !byok
            } else {
                flag(row, "billed", false)?
            })
            && nonempty(row, &["request_id"])?
            && if probe {
                byok || nonempty(row, &["hold_no"])?
            } else {
                !billed || dict_field!(row, "hold_no").is_truthy()?
            };
        Ok((!complete).then_some("Platform billing has not completed"))
    }

    #[pyfunction]
    fn response_usage<'py>(response: Obj<'py>) -> PyResult<Option<Bound<'py, PyDict>>> {
        let py = response.py();
        let Some(result) = super::response_usage(response)? else {
            return Ok(None);
        };
        Ok(Some(project!(
            py,
            result,
            prompt_tokens,
            completion_tokens,
            total_tokens
        )))
    }
    #[pyfunction]
    fn request_context_capacity<'py>(
        request_id: Obj<'py>,
        request: Obj<'py>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let py = request.py();
        let result = super::request_context_capacity(request_id, request)?;
        Ok(project!(
            py,
            result,
            scope,
            unit,
            request_id,
            attempt,
            route_identity,
            window_capacity,
            auto_compact_at,
            recent_input,
            recent_input_ratio,
            usage_basis,
            observed_at,
            status,
            current_remaining
        ))
    }
    #[pyfunction]
    fn pending_adoption<'py>(
        next: Option<&str>,
        pending: Obj<'py>,
        reasons: &Obj<'py>,
    ) -> PyResult<(bool, Obj<'py>, Obj<'py>)> {
        let py = pending.py();
        let (adopt, reason) = super::pending_adoption(
            next,
            !pending.is_none(),
            || {
                pending
                    .getattr(intern!(py, "intent"))?
                    .extract::<Option<pyo3::pybacked::PyBackedStr>>()
            },
            || pending.getattr(intern!(py, "turn_count"))?.ge(3),
        )?;
        Ok((
            adopt,
            cached!(reasons, getattr, reason;
                NEW_TASK SPECIAL_INTENT_PRESERVED MERGE_SLOTS SWITCH_REQUESTED LOW_PRIORITY_SWITCH
                INTENT_PRESERVED
            )?,
            pending,
        ))
    }
    #[pyfunction(signature=(intent, slots=None))]
    fn intent_slots(
        intent: Option<&str>,
        slots: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<Vec<&'static str>> {
        super::intent_slots(intent, |key| match slots {
            Some(s) => s.get_item(key)?.map_or(Ok(false), |v| v.is_truthy()),
            None => Ok(false),
        })
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        use pyo3::types::PyFrozenSet;
        m.add("SPECIAL_INTENTS", PyFrozenSet::new(m.py(), SPECIAL)?)?;
        m.add("LOW_PRIORITY_INTENTS", PyFrozenSet::new(m.py(), LOW)?)?;
        m.add("HIGH_PRIORITY_INTENTS", PyFrozenSet::new(m.py(), HIGH)?)?;
        native_functions!(m;
            pending_adoption, intent_slots, intent_question, valid_model_usage,
            platform_receipt_error, response_usage, frozen_context_fields,
            request_context_capacity,
        )
    }
}
#[cfg(test)]
#[test]
fn context_observation_requires_original_route_and_usage() {
    use serde_json::json;
    let request_id = json!("r");
    let mut row = json!({
        "route_identity": "a".repeat(64), "state": "completed", "attempt": 1,
        "gateway_kind": "market", "model_identity_verified": true, "gateway_attempts_verified": true,
        "_context_window": 128, "_context_input_kind": "text",
        "_context_input_receipt": {"count": 1, "observed_at": 42, "basis": "responses.usage.input_tokens"},
        "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1}
    });
    let result = request_context_capacity(&request_id, &row).unwrap();
    assert_eq!(result.recent_input_ratio, Some(0.007812));
    assert_eq!(result.current_remaining, None);
    row["gateway_attempts_verified"] = json!(false);
    assert!(request_context_capacity(&request_id, &row)
        .unwrap()
        .recent_input
        .is_none());
}
