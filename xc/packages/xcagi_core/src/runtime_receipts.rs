//! Codex agent/status.rs leaves interrupted turns unresolved. Only the
//! original XCAGI child receipt can prove its files and business outcome.
pub(crate) mod reads;
use crate::verification::{
    child, flag, nonempty, text, verification_supports_business_completion, verified_surface,
};
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PySet, PyString};
use pyo3::{intern, prelude::*};
use regex::Regex;
use std::sync::LazyLock;
type Value<'py> = Bound<'py, PyAny>;
type Dict<'py> = Bound<'py, PyDict>;

// The host checks the frozen contract first. A literal roster constrains
// the order and fields of an already authorized read, never its scope.
const COUNT: &str = r"(?:请)?只(?:报|要|给|返回|告诉我)(?P<matched>已匹配)?(?:总数|数量|个数)";

fn exact(pattern: &str) -> Regex {
    let body = pattern.replace(r"\s", r"[\s\x1c-\x1f]");
    Regex::new(&format!(r"\A(?:{body})\z")).expect("literal receipt grammar")
}

fn trim(value: &str) -> &str {
    value.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
}

#[pyfunction]
fn receipt_roster<'a>(text: &'a str, kind: &str) -> (&'a str, Vec<&'a str>) {
    static PRODUCT: LazyLock<Regex> = LazyLock::new(|| {
        exact(concat!(
            r"(?s)(?:请|帮我|请帮我)?(?:按(?:以下|下列|这些)?(?:产品|商品)?型号的(?:给定|原)?顺序(?:查询|核对)(?:产品|商品)档案",
            r"|(?:按(?:给定|原|名单)?顺序|依次|逐一)(?:查询|核对|列出)(?:以下|下列|这些)?(?:产品|商品)?型号的(?:产品|商品)?档案)",
            r"(?:[，, ]?(?:并)?(?:标出|指出|注明)(?:未找到|未匹配|缺失)的型号)?[。:：\n]\s*(?P<names>.+?)\s*[。]?"
        ))
    });
    static CONTACT: LazyLock<Regex> = LazyLock::new(|| {
        exact(concat!(
            r"(?s)(?:请|帮我|请帮我)?(?:按(?:原|名单|原名单)?顺序|依次|逐个|逐一|分别)?(?:列出|返回|给出)",
            r"(?:以下|下列|这些|每个|每位)?客户(?:的)?(?:(?:名称|姓名|档案|全名)(?:和|与|、))?",
            r"(?:联系)?(?:电话|电话号码|手机号)\s*[：:]\s*(?P<names>.+)"
        ))
    });
    static TOTAL: LazyLock<Regex> =
        LazyLock::new(|| exact(&format!(r"(?s)(?P<count>{COUNT})\s*[：:]\s*(?P<names>.+)")));
    static MODEL: LazyLock<Regex> = LazyLock::new(|| exact(r"[a-zA-Z0-9_./%+*-]{1,255}"));
    let pattern = match kind {
        "products" => &PRODUCT,
        "contacts" => &CONTACT,
        "count" => &TOTAL,
        _ => return ("", vec![]),
    };
    let Some(matched) = pattern.captures(trim(text)) else {
        return ("", vec![]);
    };
    if kind == "count" && matched.name("matched").is_none() {
        return ("", vec![]);
    }
    let count = matched.name("count").map_or("", |m| m.as_str());
    let list = matched.name("names").expect("roster names").as_str();
    let products = kind == "products";
    let delimiters = |c| matches!(c, '、' | '\n') || products && matches!(c, ',' | '，');
    let mut keys: Vec<_> = list.split(delimiters).map(trim).collect();
    let mut seen = std::collections::HashSet::new();
    let invalid = |key: &&str| {
        key.is_empty()
            || products && (!MODEL.is_match(key) || !seen.insert(key.to_ascii_lowercase()))
    };
    if keys.len() < 2 || keys.iter().any(invalid) {
        keys.clear();
    }
    (count, keys)
}

#[pyfunction]
fn receipt_count(answer: &str, output: &str, count: usize, products: bool) -> Option<bool> {
    static PRODUCT: LazyLock<Regex> = LazyLock::new(|| exact(&format!(r"{COUNT}[。.]?")));
    static CONTACT: LazyLock<Regex> = LazyLock::new(|| exact(&format!(r"{COUNT}(?:[，,。 ].*)?")));
    static VALUE: LazyLock<Regex> =
        LazyLock::new(|| exact(r"(?:共|已匹配)?\s*([0-9]+)\s*([人家位个条款]?)[。.]?"));
    let (request, units) = if products {
        (&PRODUCT, "个条款")
    } else {
        (&CONTACT, "人家位个条")
    };
    request.find(answer)?;
    Some(
        VALUE
            .captures(trim(output))
            .is_some_and(|m| m[1] == count.to_string() && units.contains(&m[2])),
    )
}

#[pyfunction]
fn employee_brief(message: &str) -> Option<(&str, String)> {
    static RELAY: LazyLock<Regex> = LazyLock::new(|| {
        exact(concat!(
            r"(?:请)?(?:实际)?(?:调用|委派|让)\s*([^，,。！？\n]{1,100}?)(?:本人)?",
            r"((?:一次)?完成[^，,。！？\n]+)?(?:[，,]完整转交以下([^，,。！？\n]+))?",
            r"[，,](?:返回员工完整答案[，,]不代答|原样转交员工(?:答复|回复|答案))"
        ))
    });
    let (instruction, body) = message.split_once('。')?;
    let matched = RELAY.captures(instruction)?;
    if trim(body).is_empty() {
        return None;
    }
    let brief = matched
        .iter()
        .skip(2)
        .flatten()
        .map(|part| trim(part.as_str()))
        .chain([trim(body)])
        .collect::<Vec<_>>()
        .join("。");
    Some((trim(matched.get(1)?.as_str()), brief))
}

enum Binding {
    Complete,
    Failed,
    Display,
}

fn bound_ids(row: &Dict<'_>, receipt: &Dict<'_>, mode: Binding) -> PyResult<bool> {
    let py = row.py();
    for (parent, key) in [
        (intern!(py, "child_run_id"), intern!(py, "run_id")),
        (intern!(py, "child_task_id"), intern!(py, "task_id")),
    ] {
        let actual = receipt.get_item(key)?;
        if matches!(mode, Binding::Display)
            && !actual
                .as_ref()
                .map(|v| v.is_truthy())
                .transpose()?
                .unwrap_or(false)
        {
            continue;
        }
        let expected = row
            .get_item(parent)?
            .unwrap_or_else(|| py.None().into_bound(py));
        if (matches!(mode, Binding::Complete) && !expected.is_truthy()?) || expected.ne(actual)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction(signature=(row,receipt,complete,steps=None))]
pub(crate) fn receipt_agreement<'py>(
    row: &Dict<'py>,
    receipt: &Dict<'py>,
    complete: bool,
    steps: Option<&Value<'py>>,
) -> PyResult<Option<Value<'py>>> {
    let py = row.py();
    let state = dict_field!(row, "state");
    let status = dict_field!(receipt, "status");
    if !state.is_truthy()? || !status.is_truthy()? {
        return Ok(None);
    }
    if complete
        && (!flag(receipt, "success", true)? || !bound_ids(row, receipt, Binding::Complete)?)
    {
        return Ok(None);
    }
    let state = state.str()?.call_method0(intern!(py, "strip"))?;
    let pending = matches!(
        state.extract::<&str>(),
        Ok("" | "claimed" | "unknown" | "interrupted" | "partial" | "timed_out")
    );
    if pending || !state.eq(status.str()?.call_method0(intern!(py, "strip"))?)? {
        return Ok(None);
    }
    if let Some(steps) = steps {
        if unknown_output(receipt.as_any(), steps)? {
            return Ok(None);
        }
    }
    Ok(Some(state))
}

pub(crate) fn valid_id(id: &str) -> bool {
    let valid = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-');
    (1..=160).contains(&id.len()) && id.bytes().all(valid)
}

#[pyfunction]
fn verified_files<'py>(
    run: &Value<'py>,
    checked: &Bound<'py, PySet>,
    artifacts: &Value<'py>,
    key: &Bound<'py, PyString>,
    draft: Option<&Value<'py>>,
) -> PyResult<Vec<(Dict<'py>, Dict<'py>)>> {
    let py = run.py();
    let mut files = Vec::new();
    let run = run.extract::<&str>().unwrap_or_default();
    if !valid_id(run) || checked.is_empty() {
        return Ok(files);
    }
    for raw in artifacts.try_iter()? {
        let Ok(item) = raw?.cast_into::<PyDict>() else {
            continue;
        };
        let Ok(meta) = dict_field!(&item, "metadata").cast_into::<PyDict>() else {
            continue;
        };
        let kind = dict_field!(&item, "artifact_type");
        let id = dict_field!(&item, "artifact_id");
        let name = dict_field!(&item, "name");
        let sha = dict_field!(&meta, "sha256");
        if !matches!(kind.extract::<&str>(), Ok("file" | "office_document"))
            || !id.extract::<&str>().is_ok_and(valid_id)
            || !name.is_instance_of::<PyString>()
            || !name.call_method0(intern!(py, "strip"))?.is_truthy()?
            || !sha.extract::<&str>().is_ok_and(crate::digest_text)
        {
            continue;
        }
        let marker = meta
            .get_item(key)?
            .unwrap_or_else(|| py.None().into_bound(py));
        let (hash, publication) = if let Some(check) = draft {
            let proof = check.call1((marker,))?;
            if proof.is_none() {
                continue;
            }
            proof.extract::<(Value<'_>, Dict<'_>)>()?
        } else if marker.is_none() {
            (marker, PyDict::new(item.py()))
        } else {
            continue;
        };
        let uri = format!("/api/agent/runs/{run}/artifacts/{}", id.extract::<&str>()?);
        if checked.contains((&id, &sha, hash))? && dict_field!(&item, "uri").eq(&uri)? {
            files.push((item, publication));
        }
    }
    Ok(files)
}

#[pyfunction]
fn browser_observation_verified(report: &Value<'_>, output: &Value<'_>) -> PyResult<bool> {
    let (Ok(report), Ok(output)) = (report.cast::<PyDict>(), output.cast::<PyDict>()) else {
        return Ok(false);
    };
    let Ok(checks) = dict_field!(report, "checks").cast_into::<PyList>() else {
        return Ok(false);
    };
    if checks.len() != 1 {
        return Ok(false);
    }
    let Ok(check) = checks.get_item(0)?.cast_into::<PyDict>() else {
        return Ok(false);
    };
    let Some(evidence) = child(&check, "evidence")? else {
        return Ok(false);
    };
    let session = dict_field!(output, "session_id");
    Ok(
        verified_surface(report, &check, &evidence, "browser_session")?
            && text(&evidence, "verification_scope", "visible_page_observation")?
            && flag(&evidence, "current_state_verified", true)?
            && nonempty(output, &["session_id"])?
            && dict_field!(&evidence, "session_id").eq(session)?,
    )
}

macro_rules! attr {
    ($obj:ident, metadata, $key:literal) => {
        dict_field!(attr!($obj, "metadata").cast_into::<PyDict>()?, $key)
    };
    ($obj:ident, $name:literal) => {
        $obj.getattr(intern!($obj.py(), $name))?
    };
}

pub(crate) use attr;

pub(crate) fn clarification(step: &Value<'_>) -> PyResult<bool> {
    Ok(attr!(step, "tool_id").eq("clarify")? && attr!(step, "action").eq("ask")?)
}

// Retain legacy mapping semantics but keep SQL-decoded dicts on the native path.
fn field<'py>(row: &Value<'py>, key: &Bound<'py, PyString>) -> PyResult<Value<'py>> {
    let py = row.py();
    if let Ok(data) = row.cast_exact::<PyDict>() {
        if let Some(item) = data.get_item(key)? {
            return Ok(item);
        }
    } else if row.is_truthy()? {
        return row.call_method1(intern!(py, "get"), (key,));
    }
    Ok(py.None().into_bound(py))
}

// Host checks are lazy. Never read preview evidence after business or surface acceptance.
fn passed(checks: &Value<'_>) -> PyResult<bool> {
    if checks.is_none() {
        return Ok(false);
    }
    for check in checks.try_iter()? {
        if !check?.is_truthy()? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// The host already verified the original file, call and output. A browser
/// recording is useful evidence, never proof of a current or external effect.
fn recorded_browser_scope(latest: &Dict<'_>) -> PyResult<Option<&'static str>> {
    if latest.len() != 1 {
        return Ok(None);
    }
    let Some((_, call)) = latest.iter().next() else {
        return Ok(None);
    };
    let py = latest.py();
    if call
        .getattr_opt(intern!(py, "tool_id"))?
        .is_none_or(|id| id.extract::<&str>().ok() != Some("browser"))
    {
        return Ok(None);
    }
    let Some(meta) = call
        .getattr_opt(intern!(py, "metadata"))?
        .and_then(|v| v.cast_into::<PyDict>().ok())
    else {
        return Ok(None);
    };
    let contract = mapping(&meta, "verification_contract")?;
    let action = dict_field!(&contract, "action");
    let (scope, read) = match action.extract::<&str>() {
        Ok("observe") => ("recorded_page_observation", true),
        Ok("execute") => ("recorded_dom_assertions", false),
        _ => return Ok(None),
    };
    let proof = mapping(&meta, "verification")?;
    let acceptance = mapping(&contract, "surface_acceptance")?;
    let Ok(checks) = dict_field!(&proof, "checks").cast_into::<PyList>() else {
        return Ok(None);
    };
    if checks.len() < 2
        || !text(&contract, "tool_id", "browser")?
        || !action.eq(call.getattr_opt(intern!(py, "action"))?)?
        || !text(&acceptance, "scope", scope)?
        || !flag(&contract, "read_only", read)?
    {
        return Ok(None);
    }
    let Ok(check) = checks.get_item(checks.len() - 1)?.cast_into::<PyDict>() else {
        return Ok(None);
    };
    let Some(evidence) = child(&check, "evidence")? else {
        return Ok(None);
    };
    Ok(
        (verified_surface(&proof, &check, &evidence, "surface_receipt")?
            && text(&evidence, "verification_scope", scope)?
            && flag(&evidence, "current_state_verified", false)?
            && nonempty(&evidence, &["receipt_artifact_id", "contract_sha256"])?
            && dict_field!(&evidence, "contract_sha256")
                .eq(dict_field!(&contract, "contract_sha256"))?)
        .then_some(scope),
    )
}

/// The original child owns each proof. Check business scope first, then
/// its own surface and finally a preview. Never read weaker evidence early.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn receipt_disposition<'py>(
    status: &str,
    unknown: bool,
    verified: bool,
    report: &Value<'py>,
    steps: &Value<'py>,
    latest: &Dict<'py>,
    browser: &Value<'py>,
    checks: (Value<'py>, Value<'py>, Value<'py>),
) -> PyResult<(String, bool, Dict<'py>, &'static str)> {
    let py = report.py();
    let mut control = false;
    if verified
        && dict_field!(report.cast::<PyDict>()?, "status").eq(intern!(py, "not_required"))?
    {
        for (_, record) in latest {
            let contract = attr!(record, metadata, "verification_contract");
            if field(&contract, intern!(py, "result_semantics"))?.eq(intern!(py, "control"))? {
                control = true;
                break;
            }
        }
    }
    let (owned, surface, preview) = checks;
    let supports = |observe: bool| -> PyResult<bool> {
        for step in steps.try_iter()? {
            let step = step?;
            let Some(call) = latest.get_item(attr!(step, "step_id"))? else {
                return Ok(false);
            };
            let meta = attr!(call, "metadata").cast_into::<PyDict>()?;
            let proof = dict_field!(&meta, "verification");
            let output = attr!(call, "output");
            let valid = if !observe {
                preview.call1((proof, output))?.is_truthy()?
            } else if browser.contains(attr!(step, "action"))? {
                browser_observation_verified(&proof, &output)?
            } else {
                let contract = dict_field!(&meta, "verification_contract");
                owned.call1((&proof, &contract, &output))?.is_truthy()?
                    || surface.call1((proof, contract, output))?.is_truthy()?
            };
            if !valid {
                return Ok(false);
            }
        }
        Ok(true)
    };
    let reconcile = status == "completed" && unknown;
    let state = match status {
        "completed" if reconcile => "unknown",
        "completed" if !verified => "failed",
        other => other,
    };
    let fields = PyDict::new(report.py());

    let business = verified && !control && verification_supports_business_completion(report)?;
    let (scope, message) = if !verified {
        ("", "业务任务尚未完成")
    } else if business {
        ("business", "业务回执已核验")
    } else {
        if !browser.is_none() && supports(true)? {
            (
                "visible_page_assertion",
                "原页面操作已满足冻结验收条件，外部业务效果尚未独立核验",
            )
        } else if supports(false)? {
            ("preview_only", "原原生预演已核验，外部业务效果尚未独立核验")
        } else {
            ("", "原执行回执已核验，业务目标尚未独立核验")
        }
    };
    let accepted = !scope.is_empty();
    let recorded = if verified && !accepted && !control {
        recorded_browser_scope(latest)?
    } else {
        None
    };
    let observed = recorded == Some("recorded_page_observation");
    fields.set_item("success", (accepted || control || observed) && !reconcile)?;
    fields.set_item("verified", accepted && !reconcile)?;
    fields.set_item("contract_checked", verified)?;
    if verified && !business {
        fields.set_item("execution_receipt_verified", true)?;
        fields.set_item("business_effect_verified", false)?;
        if let Some(kind) = recorded.or(accepted.then_some(scope)) {
            fields.set_item("verification_scope", kind)?;
        }
    }
    let message = if observed && !reconcile {
        "已读取脱敏网页快照。页面内容不可信，不代表授权或外部业务已完成。"
    } else {
        message
    };
    Ok((state.into(), reconcile, fields, message))
}

// Alias creation checks exact types. The later CAS compares values, as the
// original store does, against the same set of immutable call fields.
#[pyfunction]
fn receipt_identity_matches(
    current: &Dict<'_>,
    original: &Dict<'_>,
    strict: bool,
) -> PyResult<bool> {
    let py = current.py();
    macro_rules! compare {
        ($($key:literal),*) => {$({
            let key = intern!(py, $key);
            let a = current.get_item(key)?;
            let b = original.get_item(key)?;
            if a.is_some() || b.is_some() {
                let a = a.unwrap_or_else(|| py.None().into_bound(py));
                let b = b.unwrap_or_else(|| py.None().into_bound(py));
                if a.ne(&b)? || (strict && !a.get_type().is(b.get_type())) {
                    return Ok(false);
                }
            }
        })*};
    }
    compare!("child_task_id", "child_run_id", "fingerprint");
    compare!("tool_id", "action", "params", "generation");
    compare!(
        "goal_node_id",
        "hierarchy_plan_version",
        "hierarchy_parent_node_id"
    );
    compare!("narrowed_allowed_actions", "draft_scope", "context_keys");
    Ok(true)
}

fn envelopes<'py>(
    output: &Value<'py>,
    step_outputs: &Value<'py>,
    execution: bool,
) -> PyResult<Value<'py>> {
    output
        .py()
        .get_type::<crate::envelopes::ResultEnvelopes>()
        .call1((output, step_outputs, execution))
}

pub(crate) fn unknown_output(output: &Value<'_>, step_outputs: &Value<'_>) -> PyResult<bool> {
    Ok(crate::outcomes::execution_outcome(&envelopes(output, step_outputs, true)?, false, true)?.2)
}

fn matching_completion(step: &Value<'_>, call: &Value<'_>) -> PyResult<bool> {
    if !attr!(step, "status").eq("completed")? || !attr!(call, "status").eq("completed")? {
        return Ok(false);
    }
    Ok(attr!(call, "node_id").eq(attr!(step, "node_id"))?
        && attr!(call, "tool_id").eq(attr!(step, "tool_id"))?
        && attr!(call, "action").eq(attr!(step, "action"))?
        && attr!(call, "params").eq(attr!(step, "params"))?
        && attr!(call, "output").eq(attr!(step, "output"))?)
}

#[pyfunction]
fn receipt_http_failure(output: &Value<'_>, step_outputs: &Value<'_>) -> PyResult<bool> {
    for row in envelopes(output, step_outputs, false)?.try_iter()? {
        let code = dict_field!(row?.cast_into::<PyDict>()?, "status_code");
        if code.is_instance_of::<PyInt>() && code.ge(400)? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// A parked attempt may precede the final one. Only the latest index has
/// already checked every original attempt for unknown effects.
#[pyfunction]
fn verified_receipt_step(
    step: &Value<'_>,
    call: &Value<'_>,
    proof: &Dict<'_>,
    rows: &Value<'_>,
    step_outputs: &Value<'_>,
    latest: bool,
) -> PyResult<bool> {
    if !matching_completion(step, call)?
        || !flag(proof, "success", true)?
        || !crate::outcomes::result_error(rows)?.is_empty()
    {
        return Ok(false);
    }
    let output = attr!(step, "output");
    Ok((latest || !unknown_output(&output, step_outputs)?)
        && !receipt_http_failure(&output, step_outputs)?)
}

/// A historical denial stays visible, without granting authority to replay it.
fn legacy_http_rejection(
    run: &Value<'_>,
    step: &Value<'_>,
    call: &Value<'_>,
    step_outputs: &Value<'_>,
) -> PyResult<bool> {
    if !attr!(run, "status").eq("completed")?
        || attr!(run, metadata, "plan_revision").is_truthy()?
        || attr!(run, "steps").len()? != 1
        || attr!(run, "tool_calls").len()? != 1
        || attr!(run, "artifacts").is_truthy()?
        || attr!(call, metadata, "verification_contract").is_truthy()?
        || step.is_none()
        || !matching_completion(step, call)?
    {
        return Ok(false);
    }
    let Ok(output) = attr!(call, "output").cast_into::<PyDict>() else {
        return Ok(false);
    };
    let status = dict_field!(&output, "status_code");
    Ok(flag(&output, "success", false)?
        && status.is_exact_instance_of::<PyInt>()
        && (status.eq(401)? || status.eq(403)?)
        && crate::outcomes::legacy_rejection(&envelopes(&output, step_outputs, true)?)?)
}

/// Preserve the frozen attempt, not the step's most recent parameters.
/// Only the host may validate its original contract and independent report.
fn settled_attempt(
    run: &Value<'_>,
    step: &Value<'_>,
    call: &Value<'_>,
    step_outputs: &Value<'_>,
    attest: &Value<'_>,
    rejected: &Value<'_>,
) -> PyResult<&'static str> {
    if step.is_none() {
        return Ok("");
    }
    let py = call.py();
    let state = attr!(call, "status");
    state.hash()?;
    let failed = match state.extract::<&str>() {
        Ok("failed") => true,
        Ok("completed") => false,
        _ => return Ok(""),
    };
    let output = attr!(call, "output");
    if unknown_output(&output, step_outputs)? {
        return Ok("");
    }
    let meta = attr!(call, "metadata").cast_into::<PyDict>()?;
    let Ok(contract) = dict_field!(&meta, "verification_contract").cast_into::<PyDict>() else {
        return Ok("");
    };
    let valid = |report: bool| attest.call1((run, step, call, report))?.is_truthy();
    let (kind, confirmed) = if dict_field!(&contract, "read_only").is(PyBool::new(py, true)) {
        ("read", valid(false)?)
    } else if failed {
        (
            "not_executed",
            valid(false)? && rejected.call1((output,))?.is_truthy()?,
        )
    } else {
        let proof = dict_field!(&meta, "verification");
        let ok = field(&proof, intern!(py, "status"))?.eq(intern!(py, "verified"))?;
        ("verified_effect", ok && valid(true)?)
    };
    Ok(if confirmed { kind } else { "" })
}

fn step_for<'py>(steps: &Dict<'py>, call: &Value<'py>) -> PyResult<Value<'py>> {
    Ok(steps
        .get_item(attr!(call, "step_id"))?
        .unwrap_or_else(|| steps.py().None().into_bound(steps.py())))
}

/// Raw results commit before QC. An active worker still owns verification.
/// A blocked child must identify all pending acknowledgments before any
/// attempt can be classified, even when the first write is unresolved.
#[pyfunction]
fn child_effects<'py>(
    run: &Value<'py>,
    steps: &Dict<'py>,
    settled: &Dict<'py>,
    step_outputs: &Value<'py>,
    checks: (Value<'py>, Value<'py>, Value<'py>),
) -> PyResult<(Bound<'py, PySet>, bool)> {
    let py = run.py();
    let (waiting, attest, rejected) = checks;
    let pending = PySet::empty(py)?;
    let state = attr!(run, "status");
    let calls = attr!(run, "tool_calls");
    if state.eq(intern!(py, "blocked"))? {
        for call in calls.try_iter()? {
            let call = call?;
            if waiting
                .call1((run, step_for(steps, &call)?, &call))?
                .is_truthy()?
            {
                pending.add(attr!(call, "call_id"))?;
            }
        }
    }
    for call in calls.try_iter()? {
        let call = call?;
        let contract = attr!(call, metadata, "verification_contract");
        if field(&contract, intern!(py, "read_only"))?.is(PyBool::new(py, true)) {
            continue;
        }
        let id = attr!(call, "call_id");
        if pending.contains(&id)? {
            continue;
        }
        let step = step_for(steps, &call)?;
        let accounted = if settled.is_empty() {
            !settled_attempt(run, &step, &call, step_outputs, &attest, &rejected)?.is_empty()
        } else {
            settled.as_any().get_item(id)?.is_truthy()?
        };
        if !accounted && !legacy_http_rejection(run, &step, &call, step_outputs)? {
            return Ok((pending, true));
        }
    }
    Ok((pending, false))
}

/// Keep Python object identities for evidence and SQL keys. Validate all
/// aliases against the first call, including strict types, before any I/O.
#[pyfunction]
fn receipt_index<'py>(
    calls: &Dict<'py>,
    ordered: &Bound<'py, PyList>,
    snapshot: bool,
) -> PyResult<Option<(Dict<'py>, Dict<'py>, Bound<'py, PyList>)>> {
    let py = calls.py();
    let groups = PyDict::new(py);
    let heads = PyDict::new(py);
    let bound = PyList::empty(py);
    for id in ordered.iter() {
        let call = calls.as_any().get_item(&id)?.cast_into::<PyDict>()?;
        let task = call.as_any().get_item(intern!(py, "child_task_id"))?;
        if let Some(head) = heads.get_item(&task)? {
            if !receipt_identity_matches(&call, head.cast()?, true)? {
                return Ok(None);
            }
            let members = groups.as_any().get_item(task)?;
            members.cast::<PyList>()?.append(id)?;
        } else {
            groups.set_item(&task, PyList::new(py, [id])?)?;
            heads.set_item(task, call)?;
        }
    }
    if snapshot {
        for (_, call) in &heads {
            let row = call.cast::<PyDict>()?;
            if dict_field!(row, "read_only").is(PyBool::new(py, true)) {
                let run = dict_field!(row, "child_run_id");
                if run.is_instance_of::<PyString>()
                    && run.is_truthy()?
                    && run.call_method0(intern!(py, "isprintable"))?.is_truthy()?
                {
                    bound.append(run)?;
                }
            }
        }
    }
    Ok(Some((groups, heads, bound)))
}

/// Verify all attempts, including superseded effects, before projecting the latest.
/// Equal dicts are not interchangeable: a boolean and the number 1 compare equal.
#[pyfunction]
fn receipt_attempts<'py>(
    steps: &Value<'py>,
    calls: &Value<'py>,
    step_outputs: &Value<'py>,
) -> PyResult<Option<Dict<'py>>> {
    let py = calls.py();
    let latest = PyDict::new(py);
    let mut seen = std::collections::HashMap::new();
    for rows in [steps, calls] {
        for item in rows.try_iter()? {
            let item = item?;
            let output = item.getattr(intern!(py, "output"))?;
            // Keep the object alive while using its address for this observation.
            if seen.insert(output.as_ptr(), output.clone()).is_none()
                && unknown_output(&output, step_outputs)?
            {
                return Ok(None);
            }
            if rows.is(calls) {
                latest.set_item(item.getattr(intern!(py, "step_id"))?, item)?;
            }
        }
    }
    Ok(Some(latest))
}

#[pyfunction]
fn receipt_snapshot_matches(current: &Dict<'_>, original: &Dict<'_>) -> PyResult<bool> {
    for (id, call) in original {
        let row = current.as_any().get_item(id)?;
        if !receipt_identity_matches(row.cast()?, call.cast()?, false)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn child_call_projection<'py>(
    raw: &Dict<'py>,
    child_id: &Value<'py>,
    prior: Option<&Value<'py>>,
) -> PyResult<Option<Dict<'py>>> {
    let py = raw.py();
    let id = raw.as_any().get_item(intern!(py, "call_id"))?;
    if let Some(prior) = prior {
        let before = prior.getattr("status")?;
        before.hash()?;
        if !matches!(
            before.extract::<&str>(),
            Ok("pending" | "running" | "waiting_user")
        ) {
            return Ok(None);
        }
        let after = dict_field!(raw, "status");
        after.hash()?;
        if !matches!(
            after.extract::<&str>(),
            Ok("completed" | "failed" | "cancelled" | "blocked" | "unknown")
        ) {
            return Ok(None);
        }
        let meta = prior.getattr("metadata")?.cast_into::<PyDict>()?;
        if !text(&meta, "source", "xiaox_child_receipt")?
            || dict_field!(&meta, "child_run_id").ne(child_id)?
            || dict_field!(&meta, "child_call_id").ne(&id)?
        {
            return Ok(None);
        }
        for key in ["tool_id", "action", "step_id", "node_id"] {
            let next = raw
                .get_item(key)?
                .unwrap_or_else(|| py.None().into_bound(py));
            if prior.getattr(key)?.ne(next)? {
                return Ok(None);
            }
        }
    }
    // The original child owns verification. Only digest links enter the display copy.
    let mut meta = dict_field!(raw, "metadata");
    if !meta.is_truthy()? {
        meta = PyDict::new(py).into_any();
    }
    let public = PyDict::new(py);
    for item in meta.call_method0(intern!(py, "items"))?.try_iter()? {
        let (key, value) = item?.extract::<(Value<'_>, Value<'_>)>()?;
        let private = key.call_method1(intern!(py, "startswith"), ("verification",))?;
        if !private.is_truthy()? {
            public.set_item(key, value)?;
        }
    }
    let proof = PyDict::new(py);
    let get = intern!(py, "get");
    let digest = |name: &str, key: &str| -> PyResult<()> {
        let row = meta.call_method1(get, (name,))?;
        let value = if row.is_truthy()? {
            row.call_method1(get, (key,))?
        } else {
            py.None().into_bound(py)
        };
        proof.set_item(key, value)
    };
    digest("verification_contract", "contract_sha256")?;
    proof.set_item(
        "output_sha256",
        meta.call_method1(get, ("verification_output_sha256",))?,
    )?;
    digest("verification", "report_sha256")?;
    public.set_item("source", "xiaox_child_receipt")?;
    public.set_item("child_run_id", child_id)?;
    public.set_item("child_call_id", id)?;
    public.set_item("child_verification", proof)?;
    Ok(Some(public))
}

/// A later attempt cannot erase an unaccounted-for original write. The
/// host binds each frozen input, verifies any read artifacts and owns SQL.
#[pyfunction]
fn rejection_history<'py>(
    steps: &Dict<'py>,
    calls: &Dict<'py>,
    run: &Value<'py>,
    settled: &Dict<'py>,
    step_outputs: &Value<'py>,
    checks: (Value<'py>, Value<'py>, Value<'py>),
) -> PyResult<bool> {
    let py = calls.py();
    let attempted = PySet::empty(py)?;
    for (_, call) in calls {
        attempted.add(call.getattr(intern!(py, "step_id"))?)?
    }
    for (id, step) in steps {
        let state = step.getattr(intern!(py, "status"))?;
        state.hash()?;
        if matches!(state.extract::<&str>(), Ok("running" | "retrying"))
            || (!attempted.contains(id)?
                && (step.getattr("attempt_count")?.is_truthy()?
                    || step.getattr("started_at")?.is_truthy()?))
        {
            return Ok(false);
        }
    }
    let (attest, rejected, accepted) = checks;
    let mut safe = true;
    for (id, call) in calls {
        let kind = settled_attempt(
            run,
            &step_for(steps, &call)?,
            &call,
            step_outputs,
            &attest,
            &rejected,
        )?;
        settled.set_item(id, kind)?;
        safe &= matches!(kind, "read" | "not_executed");
    }
    // A batch requires an explicit rejection. Preserve the original scan
    // order and short circuit, even if a different attempt remains unsafe.
    let known = |id: &Value<'py>, kind: &str| settled.as_any().get_item(id)?.eq(kind);
    let mut denied = false;
    for (id, call) in calls {
        if known(&id, "not_executed")? || rejected.call1((attr!(call, "output"),))?.is_truthy()? {
            denied = true;
            break;
        }
    }
    if !denied || !safe {
        return Ok(false);
    }
    for artifact in attr!(run, "artifacts").try_iter()? {
        let meta = artifact?.getattr("metadata")?;
        if !meta.is_truthy()? {
            return Ok(false);
        }
        let id = meta.call_method1("get", ("call_id",))?;
        if !id.is_instance_of::<PyString>() || !calls.contains(&id)? || !known(&id, "read")? {
            return Ok(false);
        }
        let call = calls.as_any().get_item(id)?;
        if !accepted
            .call1((run, step_for(steps, &call)?, call))?
            .is_truthy()?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn child_completion(
    metadata: &Dict<'_>,
    steps: &Value<'_>,
    compensations: &Value<'_>,
    planned: &Value<'_>,
) -> PyResult<bool> {
    if !passed(steps)?
        || !passed(compensations)?
        || dict_field!(metadata, "compensation_pending_node_ids").is_truthy()?
    {
        return Ok(false);
    }
    let ids = PySet::empty(metadata.py())?;
    for step in planned.try_iter()? {
        ids.add(step?.getattr("node_id")?)?;
    }
    let undone = dict_field!(metadata, "compensated_node_ids");
    Ok(!undone.is_truthy()? || !ids.call_method1("intersection", (undone,))?.is_truthy()?)
}

// Read the original executor calls before any verifier-redacted phase.
// A child without a receipt still contributes an unknown outcome.
pub(crate) fn mapping<'py>(row: &Dict<'py>, key: &str) -> PyResult<Dict<'py>> {
    Ok(child(row, key)?.unwrap_or_else(|| PyDict::new(row.py())))
}

fn child_phases(
    receipt: &Dict<'_>,
    steps_type: &Value<'_>,
    states: &mut Vec<String>,
) -> PyResult<()> {
    let calls = dict_field!(receipt, "tool_calls");
    let before = states.len();
    if calls.is_truthy()? {
        for call in calls.try_iter()? {
            let Ok(call) = call?.cast_into::<PyDict>() else {
                continue;
            };
            let output = mapping(&call, "output")?;
            states.push(
                raw_execution(&output, steps_type, text(&call, "status", "running")?)?.into(),
            );
        }
    }
    if states.len() == before {
        let dimensions = mapping(receipt, "state_dimensions")?;
        let phase = dict_field!(dimensions, "execution_status");
        let state = match phase.extract::<&str>().unwrap_or_default() {
            s @ ("not_started" | "queued" | "running" | "waiting" | "paused" | "completed"
            | "partial" | "failed" | "cancelled" | "unknown") => s,
            _ if flag(receipt, "verified", true)? && text(receipt, "status", "completed")? => {
                "completed"
            }
            _ => raw_execution(receipt, steps_type, false)?,
        };
        states.push(state.into());
    }
    Ok(())
}

#[pyfunction]
fn raw_execution(
    output: &Value<'_>,
    steps_type: &Value<'_>,
    running: bool,
) -> PyResult<&'static str> {
    crate::outcomes::execution_phase(&envelopes(output, steps_type, true)?, running)
}

fn local_phases(
    run: &Value<'_>,
    meta: &Dict<'_>,
    steps_type: &Value<'_>,
    states: &mut Vec<String>,
) -> PyResult<()> {
    let latest = PyDict::new(run.py());
    for call in attr!(run, "tool_calls").try_iter()? {
        let call = call?;
        latest.set_item(attr!(call, "step_id"), call)?;
    }
    let decision = mapping(meta, "approval_decision")?;
    for step in attr!(run, "steps").try_iter()? {
        let step = step?;
        let status = attr!(step, "status");
        if status.eq("skipped")? || clarification(&step)? {
            continue;
        }
        let id = attr!(step, "step_id");
        if let Some(call) = latest.get_item(&id)? {
            states.push(
                raw_execution(
                    &attr!(call, "output"),
                    steps_type,
                    attr!(call, "status").eq("running")?,
                )?
                .into(),
            );
        } else if status.eq("pending")?
            || status.eq("waiting_user")?
            || ((text(&decision, "decision", "rejected")?
                || text(&decision, "decision", "expired")?)
                && dict_field!(&decision, "step_id").eq(id)?)
        {
            states.push("not_started".into());
        }
    }
    Ok(())
}

#[pyfunction]
fn run_execution(
    run: &Value<'_>,
    children: &Bound<'_, PyList>,
    steps_type: &Value<'_>,
) -> PyResult<String> {
    let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
    let native = mapping(&meta, "xiaox_runtime")?;
    let result = mapping(
        &attr!(run, "final_output").cast_into::<PyDict>()?,
        "xiaox_result",
    )?;
    // Loss of observation takes priority even over a previously running worker.
    if text(
        &result,
        "error_code",
        "runtime_event_reconciliation_required",
    )? && flag(&result, "reconciliation_required", true)?
        && text(&result, "execution_state", "unknown")?
    {
        return Ok("unknown".into());
    }
    let mut states = Vec::new();
    if children.is_empty() {
        local_phases(run, &meta, steps_type, &mut states)?;
    } else {
        for row in children {
            child_phases(&mapping(row.cast()?, "receipt")?, steps_type, &mut states)?;
        }
    }
    let coordinating = dict_field!(&native, "coordinator_active").is_truthy()?
        && text(&native, "active_phase", "execution")?
        && text(&native, "runtime_status", "running")?;
    if let Some(status) = crate::dispatch::execution_rollup(states, coordinating) {
        return Ok(status.into());
    }
    let status = attr!(run, "status");
    let status = status.extract::<&str>().unwrap_or_default();
    let runtime = dict_field!(&native, "runtime_status");
    Ok(match runtime.extract::<&str>().unwrap_or_default() {
        _ if text(&result, "execution_state", "blocked")?
            && text(&result, "error_code", "runtime_qualification_required")? =>
        {
            "blocked"
        }
        // A later verifier failure cannot erase the candidate it received.
        _ if dict_field!(
            mapping(&meta, "runtime_goal_verification_task")?,
            "input_digest"
        )
        .is_truthy()? =>
        {
            "completed"
        }
        _ if dict_field!(&native, "waiting_input").is_truthy()? => "waiting",
        s @ ("completed" | "failed" | "cancelled" | "paused") => s,
        "not_started" if status == "queued" => "queued",
        "not_started" => "not_started",
        _ if dict_field!(&meta, "approval_decision").is_truthy()?
            || dict_field!(&meta, "approval_timeout").is_truthy()? =>
        {
            "not_started"
        }
        _ => match status {
            "queued" | "running" | "paused" | "cancelled" => status,
            "planning" => "not_started",
            "retrying" => "running",
            "waiting_user" => "waiting",
            _ => "unknown",
        },
    }
    .into())
}

#[pyfunction]
fn reservation_settled(call: &Value<'_>) -> PyResult<bool> {
    let Ok(row) = call.cast::<PyDict>() else {
        return Ok(false);
    };
    Ok(
        dict_field!(row, "reservation_state").eq(intern!(row.py(), "settled"))?
            && dict_field!(row, "reservation_units").eq(0)?,
    )
}

#[pyfunction]
fn models_closed(models: &Value<'_>) -> PyResult<bool> {
    let Ok(records) = models.cast::<PyDict>() else {
        return Ok(false);
    };
    for (_, item) in records {
        let Ok(row) = item.cast::<PyDict>() else {
            return Ok(false);
        };
        if !crate::request::gateway_terminal(row)? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Like Codex rollout_reconstruction, resume from a complete checkpoint only.
/// A synchronous handoff must also have settled the entire original ledger.
#[pyfunction]
fn continuation_refusal(
    metadata: &Dict<'_>,
    requests: &Dict<'_>,
    models: &Value<'_>,
    calls: &Value<'_>,
) -> PyResult<Option<(&'static str, &'static str)>> {
    use crate::review_schedule::valid_recovery_time;
    let unsettled = Some(("reconciliation_required", "原同步请求或调用尚未结清"));
    if !models_closed(models)?
        || dict_field!(metadata, "model_reconciliation_required").is_truthy()?
    {
        return Ok(unsettled);
    }
    for (_, item) in requests {
        let Ok(row) = item.cast::<PyDict>() else {
            return Ok(unsettled);
        };
        let Ok(result) = dict_field!(row, "result").cast_into::<PyDict>() else {
            return Ok(unsettled);
        };
        if !dict_field!(row, "state").eq(intern!(row.py(), "returned"))?
            || dict_field!(&result, "execution_state").eq(intern!(row.py(), "unknown"))?
            || dict_field!(&result, "reconciliation_required").is_truthy()?
        {
            return Ok(unsettled);
        }
    }
    let Ok(calls) = calls.cast::<PyDict>() else {
        return Ok(unsettled);
    };
    if calls.is_empty() {
        return Ok(unsettled);
    }
    for (_, call) in calls {
        if !reservation_settled(&call)? {
            return Ok(unsettled);
        }
    }
    let py = metadata.py();
    let zero = 0_i32.into_pyobject(py)?.into_any();
    let reserved = metadata
        .get_item(intern!(py, "active_reserved_seconds"))?
        .unwrap_or_else(|| zero.clone());
    let exhausted = "runtime_budget_exhausted";
    if !valid_recovery_time(&reserved)? {
        return Ok(Some((exhausted, "原任务未知活动占额无效")));
    }
    let budget = Some((exhausted, "原同步运行预算无效或已耗尽"));
    let Some(config) = child(metadata, "runtime_config")? else {
        return Ok(budget);
    };
    let spent = metadata
        .get_item(intern!(py, "active_seconds"))?
        .unwrap_or(zero);
    let limit = dict_field!(&config, "max_active_seconds");
    let count = dict_field!(&config, "max_model_calls");
    if !valid_recovery_time(&spent)?
        || !valid_recovery_time(&limit)?
        || limit.le(0)?
        || limit.gt(3570)?
        || spent.add(&reserved)?.ge(limit)?
        || !count.is_exact_instance_of::<PyInt>()
        || count.le(models.len()?)?
        || count.gt(1000)?
    {
        return Ok(budget);
    }
    Ok(None)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    reads::register(m)?;
    m.add_function(wrap_pyfunction!(reservation_settled, m)?)?;
    m.add_function(wrap_pyfunction!(models_closed, m)?)?;
    m.add_function(wrap_pyfunction!(continuation_refusal, m)?)?;
    m.add_function(wrap_pyfunction!(raw_execution, m)?)?;
    m.add_function(wrap_pyfunction!(run_execution, m)?)?;
    m.add_function(wrap_pyfunction!(verified_receipt_step, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_http_failure, m)?)?;
    m.add_function(wrap_pyfunction!(child_effects, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_index, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_attempts, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_snapshot_matches, m)?)?;
    m.add_function(wrap_pyfunction!(rejection_history, m)?)?;
    m.add_function(wrap_pyfunction!(child_completion, m)?)?;
    m.add_function(wrap_pyfunction!(child_call_projection, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_identity_matches, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_disposition, m)?)?;
    m.add_function(wrap_pyfunction!(browser_observation_verified, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_roster, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_count, m)?)?;
    m.add_function(wrap_pyfunction!(employee_brief, m)?)?;
    m.add_function(wrap_pyfunction!(receipt_agreement, m)?)?;
    m.add_function(wrap_pyfunction!(verified_files, m)?)
}
