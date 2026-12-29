//! Codex agent/status.rs leaves interrupted turns unresolved. Only the
//! original XCAGI child receipt can prove its files and business outcome.
pub mod reads;

#[cfg(feature = "python")]
use crate::verification::{child, flag, nonempty, text, verified_surface};
use crate::{
    outcomes::Receipt,
    plan::{required, Record},
    verification::{business_completion, Report},
};
#[cfg(feature = "python")]
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyList, PySet, PyString},
};
use regex::Regex;
use std::sync::LazyLock;
#[cfg(feature = "python")]
type Value<'py> = Bound<'py, PyAny>;
#[cfg(feature = "python")]
type Dict<'py> = Bound<'py, PyDict>;

// The host checks the frozen contract first. A literal roster constrains
// the order and fields of an already authorized read, never its scope.
const COUNT: &str = r"(?:请)?只(?:报|要|给|返回|告诉我)(?P<matched>已匹配)?(?:总数|数量|个数)";

fn exact(pattern: &str) -> Regex {
    let body = pattern.replace(r"\s", r"[\s\x1c-\x1f]");
    Regex::new(&format!(r"\A(?:{body})\z")).expect("literal receipt grammar")
}

pub(crate) fn trim(value: &str) -> &str {
    value.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn receipt_roster<'a>(text: &'a str, kind: &str) -> (&'a str, Vec<&'a str>) {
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

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn receipt_count(answer: &str, output: &str, count: usize, products: bool) -> Option<bool> {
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

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn employee_brief(message: &str) -> Option<(&str, String)> {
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

pub(crate) enum Binding {
    Complete,
    Failed,
    Display,
}

pub(crate) fn bound_ids<R: Record>(row: &R, receipt: &R, mode: Binding) -> Result<bool, R::Error> {
    for (parent, key) in [("child_run_id", "run_id"), ("child_task_id", "task_id")] {
        let actual = receipt.field(key)?;
        if matches!(mode, Binding::Display) && !actual.truthy()? {
            continue;
        }
        let expected = row.field(parent)?;
        if (matches!(mode, Binding::Complete) && !expected.truthy()?)
            || expected.different(&actual)?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Each source has its own revision clock. The last recorded version wins
/// for duplicate IDs, but every incoming row must be current.
pub fn stale_sources<K, V, E, I: IntoIterator<Item = Result<(K, V), E>>>(
    previous: I,
    current: I,
    mut versions: impl crate::history::Index<K, V, E>,
    older: impl Fn(Option<V>, V) -> Result<bool, E>,
) -> Result<bool, E> {
    for pair in previous {
        let (id, version) = pair?;
        versions.put(id, version)?;
    }
    for pair in current {
        let (id, version) = pair?;
        if older(versions.lookup(&id)?, version)? {
            return Ok(true);
        }
    }
    Ok(false)
}

#[cfg(feature = "python")]
fn source_versions<'py>(
    manifest: Value<'py>,
) -> PyResult<impl Iterator<Item = PyResult<(Value<'py>, Value<'py>)>>> {
    let py = manifest.py();
    let sources = if manifest.is_truthy()? {
        manifest
            .cast::<PyDict>()?
            .get_item(intern!(py, "sources"))?
            .map(|v| v.try_iter())
            .transpose()?
    } else {
        None
    };
    let run = intern!(py, "run_id");
    let version = intern!(py, "version");
    Ok(sources.into_iter().flatten().map(move |source| {
        let source = source?;
        Ok((source.get_item(run)?, source.get_item(version)?))
    }))
}

// Codex codex_thread.rs fences updates to the expected turn. A business
// child can also change through descendants without advancing its own clock.
pub enum ReceiptUpdate<R> {
    Accept(R),
    Stale,
    Unverified,
    Foreign,
}

pub fn original_receipt<R: Record>(
    original: &R,
    before: &R,
    previous: &R,
    mut row: R,
    read: Option<impl FnOnce() -> Result<R, R::Error>>,
) -> Result<ReceiptUpdate<R>, R::Error> {
    use ReceiptUpdate::*;
    if let Some(read) = read {
        let manifest = row.field("result_manifest")?;
        let changed = !previous.is_null()
            && before.same(&row.field("child_updated_at")?)?
            && manifest.different(previous)?;
        if changed || original.field("goal_node_id")?.truthy()? {
            let authority = read()?;
            let confirmed = authority.field("result_manifest")?;
            if changed && (confirmed.is_null() || confirmed.different(&manifest)?) {
                return Ok(Stale);
            }
            for key in ["success", "verified"] {
                if row.field(key)?.is_true() && !authority.field(key)?.is_true() {
                    return Ok(Unverified);
                }
            }
            row = authority;
        }
    }
    if !bound_ids(original, &row, Binding::Failed)?
        || (!original.field("child_run_id")?.truthy()?
            && !matches!(row.field("status")?.string(), Some("claimed" | "unknown")))
    {
        return Ok(Foreign);
    }
    Ok(Accept(row))
}

#[cfg(feature = "python")]
#[pyfunction(signature=(call,child_id,receipt,read,error))]
fn accept_call_receipt<'py>(
    call: &Dict<'py>,
    child_id: &Value<'py>,
    mut receipt: Option<Dict<'py>>,
    read: Option<&Value<'py>>,
    error: &Value<'py>,
) -> PyResult<Option<Dict<'py>>> {
    let reject = |code: &str, msg: &str| error.call1((code, msg)).map(PyErr::from_value);
    let py = call.py();
    let bound = call.as_any().get_item(intern!(py, "child_run_id"))?;
    let prior = dict_field!(call, "receipt");
    let prior = prior
        .cast_into::<PyDict>()
        .unwrap_or_else(|_| PyDict::new(py));
    if let Some(row) = receipt {
        let original = if bound.is_truthy()? {
            call.clone()
        } else {
            let copy = call.copy()?;
            copy.set_item("child_run_id", child_id)?;
            copy
        };
        let before = dict_field!(&prior, "child_updated_at");
        let previous = dict_field!(&prior, "result_manifest");
        use ReceiptUpdate::*;
        let source = &original;
        let read = read.map(|read| move || read.call1((source.copy()?,)));
        let verified =
            original_receipt(original.as_any(), &before, &previous, row.into_any(), read)?;
        let row = match verified {
            Accept(value) => value.cast_into::<PyDict>()?,
            Stale => return Ok(None),
            Unverified => {
                return Err(reject(
                    "evidence_mismatch",
                    "目标完成必须由原业务任务的独立回读证明",
                )?)
            }
            Foreign => {
                return Err(reject(
                    "evidence_mismatch",
                    "业务回执与原任务或执行标识不一致",
                )?)
            }
        };
        if stale_sources(
            source_versions(previous)?,
            source_versions(dict_field!(&row, "result_manifest"))?,
            PyDict::new(py),
            |old, new| {
                old.unwrap_or_else(|| intern!(py, "").clone().into_any())
                    .gt(new)
            },
        )? {
            return Ok(None);
        }
        let after = dict_field!(&row, "child_updated_at");
        let clock = |value: Value<'py>| -> PyResult<_> {
            Ok(if value.is_truthy()? {
                value
            } else {
                intern!(call.py(), "").clone().into_any()
            })
        };
        if (after.is_truthy()? || !dict_field!(&row, "status").eq(intern!(py, "unknown"))?)
            && clock(before)?.gt(clock(after)?)?
        {
            return Ok(None);
        }
        receipt = Some(row);
    }
    if child_id.is_truthy()? {
        if bound.ne("")? && bound.ne(child_id)? {
            return Err(reject("call_conflict", "调用已绑定另一业务任务")?);
        }
        call.set_item("child_run_id", child_id)?;
        if dict_field!(&prior, "run_id").ne(child_id)? {
            call.set_item("state", "submitted")?;
        }
    }
    Ok(receipt)
}

fn pending(label: Option<&str>) -> bool {
    matches!(
        label,
        Some("" | "claimed" | "unknown" | "interrupted" | "partial" | "timed_out")
    )
}

/// Normalize legacy host labels lazily, only after validating original IDs.
/// The dynamic adapter keeps str().strip(), including custom equality and errors.
fn agree<R: Record + Receipt, L>(
    row: &R,
    receipt: &R,
    complete: bool,
    strip: impl Fn(R) -> Result<L, R::Error>,
    pending: impl Fn(&L) -> bool,
    same: impl Fn(&L, L) -> Result<bool, R::Error>,
    unknown: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<Option<L>, R::Error> {
    let state = row.field("state")?;
    let status = receipt.field("status")?;
    if !state.truthy()?
        || !status.truthy()?
        || (complete && (!receipt.yes("success")? || !bound_ids(row, receipt, Binding::Complete)?))
    {
        return Ok(None);
    }
    let state = strip(state)?;
    if pending(&state) || !same(&state, strip(status)?)? || unknown()? {
        return Ok(None);
    }
    Ok(Some(state))
}

pub fn original_agreement<'a>(
    row: &'a serde_json::Value,
    receipt: &'a serde_json::Value,
    complete: bool,
) -> Option<&'a str> {
    agree(
        &row,
        &receipt,
        complete,
        |v| Ok(v.as_str().map(trim)),
        |s| pending(*s),
        |a, b| Ok(a.is_some() && *a == b),
        || Ok(crate::outcomes::execution_facts(receipt, true).2),
    )
    .unwrap()
    .flatten()
}

#[cfg(feature = "python")]
#[pyfunction(signature=(row,receipt,complete,steps=None))]
pub(crate) fn receipt_agreement<'py>(
    row: &Dict<'py>,
    receipt: &Dict<'py>,
    complete: bool,
    steps: Option<&Value<'py>>,
) -> PyResult<Option<Value<'py>>> {
    agree(
        row.as_any(),
        receipt.as_any(),
        complete,
        |v| v.str()?.call_method0(intern!(v.py(), "strip")),
        |s| pending(s.extract().ok()),
        |a, b| a.eq(b),
        || steps.map_or(Ok(false), |steps| unknown_output(receipt.as_any(), steps)),
    )
}

/// A verified failure of a write also needs proof that it had no effect.
pub fn settled_failure<R: Receipt>(
    state: &str,
    receipt: &R,
    read: bool,
    rejected: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    Ok(matches!(state, "failed" | "not_started" | "not_executed")
        && receipt.no("success")?
        && (read || rejected()?))
}

/// Resume can consume an accepted read without claiming a verified write.
/// Failed writes still require the original explicit no-effect proof.
#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn settled_receipt<'py>(
    row: &Dict<'py>,
    steps: &Value<'py>,
    rejected: &Value<'py>,
    continuation: bool,
) -> PyResult<bool> {
    let Some(receipt) = child(row, "receipt")? else {
        return Ok(false);
    };
    let state = receipt_agreement(row, &receipt, false, Some(steps))?;
    let read = flag(row, "read_only", true)?;
    let state = state.as_ref().and_then(|s| s.extract::<&str>().ok());
    match state {
        Some("cancelled" | "rejected" | "completed") if continuation && read => {
            if flag(&receipt, "reconciliation_required", true)? {
                return Ok(false);
            }
            if state == Some("completed") {
                return Ok(flag(&receipt, "success", true)?
                    && business_completion(&dict_field!(&receipt, "verification"))?);
            }
            flag(&receipt, "success", false)
        }
        _ => settled_failure(state.unwrap_or_default(), receipt.as_any(), read, || {
            rejected.call1((&receipt,))?.is_truthy()
        }),
    }
}

#[cfg(feature = "python")]
use crate::manifest::valid_id;

#[cfg(feature = "python")]
fn file_identity(run: &str, item: &Dict<'_>, id: &Value<'_>, sha: &Value<'_>) -> PyResult<bool> {
    let kind = dict_field!(item, "artifact_type");
    let aid = id.extract::<&str>().unwrap_or_default();
    Ok(valid_id(aid)
        && matches!(kind.extract::<&str>(), Ok("file" | "office_document"))
        && sha.extract::<&str>().is_ok_and(crate::digest_text)
        && dict_field!(item, "uri").eq(format!("/api/agent/runs/{run}/artifacts/{aid}"))?)
}

/// Scope identity to the originating run, as in Codex thread_attachments.rs.
/// A conflicting version stays hidden even if a later copy matches the first.
#[cfg(feature = "python")]
#[pyfunction]
fn record_receipt_file<'py>(
    files: &Dict<'py>,
    run: &str,
    item: &Dict<'py>,
    key: &Bound<'py, PyString>,
    publication: Option<&Dict<'py>>,
) -> PyResult<()> {
    use crate::memory_graph::object;
    let py = item.py();
    let Some(meta) = child(item, "metadata")? else {
        return Ok(());
    };
    let id = dict_field!(item, "artifact_id");
    let sha = dict_field!(&meta, "sha256");
    // Direct receipts already passed verified_files. A descendant must
    // independently match its original manifest and must never be a draft.
    if publication.is_none()
        && (!valid_id(run) || meta.contains(key)? || !file_identity(run, item, &id, &sha)?)
    {
        return Ok(());
    }
    let name = item
        .get_item("name")?
        .unwrap_or_else(|| PyString::new(py, "").into_any());
    let row = object!(py; run_id:run,artifact_id:&id,name:name,uri:dict_field!(item,"uri"),
        artifact_type:dict_field!(item,"artifact_type"),metadata:object!(py;sha256:sha));
    if let Some(extra) = publication {
        row.update(extra.as_mapping())?;
    }
    let identity = (run, &id);
    let Some(prior) = files.get_item(identity)? else {
        return files.set_item(identity, row);
    };
    if let Ok(old) = prior.cast::<PyDict>() {
        if (publication.is_none() && old.ne(&row)?)
            || dict_field!(old, "metadata").ne(dict_field!(&row, "metadata"))?
            || dict_field!(old, "artifact_type").ne(dict_field!(&row, "artifact_type"))?
        {
            files.set_item(identity, py.None())?;
        }
    }
    Ok(())
}

#[cfg(feature = "python")]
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
        let Some(meta) = child(&item, "metadata")? else {
            continue;
        };
        let id = dict_field!(&item, "artifact_id");
        let sha = dict_field!(&meta, "sha256");
        let name = dict_field!(&item, "name");
        if !file_identity(run, &item, &id, &sha)?
            || !name.is_instance_of::<PyString>()
            || !name.call_method0(intern!(py, "strip"))?.is_truthy()?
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
        if checked.contains((&id, &sha, hash))? {
            files.push((item, publication));
        }
    }
    Ok(files)
}

#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
macro_rules! attr {
    ($obj:ident, metadata, $key:literal) => {
        dict_field!(attr!($obj, "metadata").cast_into::<PyDict>()?, $key)
    };
    ($obj:ident, $name:literal) => {
        $obj.getattr(intern!($obj.py(), $name))?
    };
}

#[cfg(feature = "python")]
pub(crate) use attr;

#[cfg(feature = "python")]
pub(crate) fn clarification(step: &Value<'_>) -> PyResult<bool> {
    Ok(attr!(step, "tool_id").eq("clarify")? && attr!(step, "action").eq("ask")?)
}

// Retain legacy mapping semantics but keep SQL-decoded dicts on the native path.
#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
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

#[derive(Debug)]
pub struct Disposition<'a> {
    pub state: &'a str,
    pub reconcile: bool,
    pub success: bool,
    pub verified: bool,
    pub execution_only: bool,
    pub scope: Option<&'static str>,
    pub message: &'static str,
}

/// The host binds the original proof to the frozen contract. A verified
/// preview or observation never attests an external business effect.
pub fn disposition<'a, R: Report>(
    status: &'a str,
    unknown: bool,
    verified: bool,
    control: bool,
    report: &R,
    mut supports: impl FnMut(bool) -> Result<bool, R::Error>,
    recorded: impl FnOnce() -> Result<Option<&'static str>, R::Error>,
) -> Result<Disposition<'a>, R::Error> {
    let reconcile = status == "completed" && unknown;
    let state = match status {
        "completed" if reconcile => "unknown",
        "completed" if !verified => "failed",
        other => other,
    };
    let business = verified && !control && business_completion(report)?;
    let (scope, message) = if !verified {
        ("", "业务任务尚未完成")
    } else if business {
        ("business", "业务回执已核验")
    } else if supports(true)? {
        (
            "visible_page_assertion",
            "原页面操作已满足冻结验收条件，外部业务效果尚未独立核验",
        )
    } else if supports(false)? {
        ("preview_only", "原原生预演已核验，外部业务效果尚未独立核验")
    } else {
        ("", "原执行回执已核验，业务目标尚未独立核验")
    };
    let accepted = !scope.is_empty();
    let recorded = if verified && !accepted && !control {
        recorded()?
    } else {
        None
    };
    let observed = recorded == Some("recorded_page_observation");
    let message = if observed && !reconcile {
        "已读取脱敏网页快照。页面内容不可信，不代表授权或外部业务已完成。"
    } else {
        message
    };
    Ok(Disposition {
        state,
        reconcile,
        success: (accepted || control || observed) && !reconcile,
        verified: accepted && !reconcile,
        execution_only: verified && !business,
        scope: recorded.or(accepted.then_some(scope)),
        message,
    })
}

/// The original child owns each proof. Check business scope first, then
/// its own surface and finally a preview. Never read weaker evidence early.
#[cfg(feature = "python")]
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
    let result = disposition(
        status,
        unknown,
        verified,
        control,
        report,
        |observe| Ok((!observe || !browser.is_none()) && supports(observe)?),
        || recorded_browser_scope(latest),
    )?;
    let fields = PyDict::new(py);
    fields.set_item("success", result.success)?;
    fields.set_item("verified", result.verified)?;
    fields.set_item("contract_checked", verified)?;
    if result.execution_only {
        fields.set_item("execution_receipt_verified", true)?;
        fields.set_item("business_effect_verified", false)?;
        if let Some(kind) = result.scope {
            fields.set_item("verification_scope", kind)?;
        }
    }
    Ok((
        result.state.into(),
        result.reconcile,
        fields,
        result.message,
    ))
}

// Alias creation checks exact types. The later CAS compares values, as the
// original store does, against the same set of immutable call fields.
pub fn identity_matches<R: Record>(
    current: &R,
    original: &R,
    same_type: impl Fn(&R, &R) -> bool,
) -> Result<bool, R::Error> {
    macro_rules! compare {
        ($($key:literal),*) => {$({
            let a = current.get($key)?;
            let b = original.get($key)?;
            if a.is_some() || b.is_some() {
                let a = a.unwrap_or_else(|| current.null());
                let b = b.unwrap_or_else(|| original.null());
                if a.different(&b)? || !same_type(&a, &b) { return Ok(false); }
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

#[cfg(feature = "python")]
#[pyfunction]
fn receipt_identity_matches(
    current: &Dict<'_>,
    original: &Dict<'_>,
    strict: bool,
) -> PyResult<bool> {
    identity_matches(current.as_any(), original.as_any(), |a, b| {
        !strict || a.get_type().is(b.get_type())
    })
}

#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
pub(crate) fn unknown_output(output: &Value<'_>, step_outputs: &Value<'_>) -> PyResult<bool> {
    Ok(crate::outcomes::execution_outcome(&envelopes(output, step_outputs, true)?, false, true)?.2)
}

pub fn matching_completion<R: Record>(step: &R, call: &R) -> Result<bool, R::Error> {
    if !required!(step, "status").equals("completed")?
        || !required!(call, "status").equals("completed")?
    {
        return Ok(false);
    }
    macro_rules! same {
        ($key:literal) => {
            required!(call, $key).same(&required!(step, $key))?
        };
    }
    Ok(same!("node_id")
        && same!("tool_id")
        && same!("action")
        && same!("params")
        && same!("output"))
}

pub fn verified_step<R: Record + Receipt>(
    step: &R,
    call: &R,
    proof: &R,
    latest: bool,
    has_error: impl FnOnce() -> Result<bool, R::Error>,
    unknown: impl FnOnce(&R) -> Result<bool, R::Error>,
    http_failure: impl FnOnce(&R) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    if !matching_completion(step, call)? || !proof.yes("success")? || has_error()? {
        return Ok(false);
    }
    let output = required!(step, "output");
    Ok((latest || !unknown(&output)?) && !http_failure(&output)?)
}

#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
#[pyfunction]
fn verified_receipt_step(
    step: &Value<'_>,
    call: &Value<'_>,
    proof: &Dict<'_>,
    rows: &Value<'_>,
    step_outputs: &Value<'_>,
    latest: bool,
) -> PyResult<bool> {
    verified_step(
        step,
        call,
        proof.as_any(),
        latest,
        || Ok(!crate::outcomes::result_error(rows)?.is_empty()),
        |output| unknown_output(output, step_outputs),
        |output| receipt_http_failure(output, step_outputs),
    )
}

/// A historical denial stays visible, without granting authority to replay it.
#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
fn step_for<'py>(steps: &Dict<'py>, call: &Value<'py>) -> PyResult<Value<'py>> {
    Ok(steps
        .get_item(attr!(call, "step_id"))?
        .unwrap_or_else(|| steps.py().None().into_bound(steps.py())))
}

/// Raw results commit before QC. An active worker still owns verification.
/// A blocked child must identify all pending acknowledgments before any
/// attempt can be classified, even when the first write is unresolved.
#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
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

pub fn child_complete<R: Receipt>(
    metadata: &R,
    steps: impl FnOnce() -> Result<bool, R::Error>,
    compensations: impl FnOnce() -> Result<bool, R::Error>,
    overlap: impl FnOnce() -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    Ok(steps()?
        && compensations()?
        && !metadata.marked("compensation_pending_node_ids")?
        && !overlap()?)
}

#[cfg(feature = "python")]
#[pyfunction]
fn child_completion(
    metadata: &Dict<'_>,
    steps: &Value<'_>,
    compensations: &Value<'_>,
    planned: &Value<'_>,
) -> PyResult<bool> {
    child_complete(
        metadata.as_any(),
        || passed(steps),
        || passed(compensations),
        || {
            let ids = PySet::empty(metadata.py())?;
            for step in planned.try_iter()? {
                ids.add(step?.getattr("node_id")?)?;
            }
            let undone = dict_field!(metadata, "compensated_node_ids");
            Ok(undone.is_truthy()? && ids.call_method1("intersection", (undone,))?.is_truthy()?)
        },
    )
}

// Read the original executor calls before any verifier-redacted phase.
// A child without a receipt still contributes an unknown outcome.
#[cfg(feature = "python")]
pub(crate) fn mapping<'py>(row: &Dict<'py>, key: &str) -> PyResult<Dict<'py>> {
    Ok(child(row, key)?.unwrap_or_else(|| PyDict::new(row.py())))
}

#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
#[pyfunction]
fn raw_execution(
    output: &Value<'_>,
    steps_type: &Value<'_>,
    running: bool,
) -> PyResult<&'static str> {
    crate::outcomes::execution_phase(&envelopes(output, steps_type, true)?, running)
}

#[cfg(feature = "python")]
fn local_phases(
    run: &Value<'_>,
    meta: &Dict<'_>,
    steps_type: &Value<'_>,
    states: &mut Vec<String>,
) -> PyResult<()> {
    let latest = crate::reverify::by_step(&attr!(run, "tool_calls"))?;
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

#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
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
#[cfg(feature = "python")]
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

#[cfg(feature = "python")]
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    reads::register(m)?;
    m.add_function(wrap_pyfunction!(accept_call_receipt, m)?)?;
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
    m.add_function(wrap_pyfunction!(settled_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(record_receipt_file, m)?)?;
    m.add_function(wrap_pyfunction!(verified_files, m)?)
}

#[test]
fn only_bound_uncompensated_originals_prove_completion() {
    use serde_json::json;
    let row = json!({"state":"completed","child_task_id":"t","child_run_id":"r"});
    let mut proof = json!({"status":"completed","success":true,"task_id":"t","run_id":"r"});
    assert_eq!(original_agreement(&row, &proof, true), Some("completed"));
    proof["task_id"] = json!("other");
    assert_eq!(original_agreement(&row, &proof, true), None);
    proof["task_id"] = json!("t");
    proof["reconciliation_required"] = json!(true);
    assert_eq!(original_agreement(&row, &proof, true), None);
    assert!(!identity_matches(&&row, &&json!({"child_task_id":"other"}), |_, _| true).unwrap());
    let step = json!({"status":"completed","node_id":"n","tool_id":"t","action":"a","params":{},"output":{}});
    assert!(matching_completion(&&step, &&step).unwrap());
    assert!(!matching_completion(&&step, &&proof).unwrap());
    assert!(!child_complete(&&row, || Ok(true), || Ok(true), || Ok(true)).unwrap());
    let decision = disposition(
        "completed",
        true,
        true,
        false,
        &&proof,
        |observe| Ok(!observe),
        || panic!(),
    )
    .unwrap();
    assert!(
        decision.reconcile && decision.execution_only && !decision.success && !decision.verified
    );
    assert!(!reads::failed_part(&&json!({"pending_approval":true})).unwrap());
    let failed =
        json!({"state":"failed","read_only":true,"receipt":{"status":"failed","success":false}});
    assert!(!reads::failed_reads(
        || Ok([Ok(&failed)]),
        || Ok(Some(&failed)),
        true,
        |_| panic!(),
        |_| panic!(),
        |_, _| panic!()
    )
    .unwrap());
}
