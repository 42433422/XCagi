//! Match only host-authorized dialogue rows, in source order. SQL scope,
//! revision checks and live execution leases remain with the caller.
use crate::history::Index;

use crate::runtime_receipts::trim;
use regex::Regex;
use std::sync::LazyLock;

// The host also treats information separators as Unicode whitespace.
macro_rules! grammar {
    ($($name:ident = $pattern:literal;)*) => {$(
        static $name: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(&$pattern.replace(r"\s", r"[\s\x1c-\x1f]")).expect("dialogue directive")
        });
    )*};
}

pub mod metrics;

grammar! {
    QUOTE = r#"“[^”]*(?:”|$)|‘[^’]*(?:’|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|"[^"]*(?:"|$)|```(?s:.*?)(?:```|$)|`[^`]*(?:`|$)"#;
    DOCUMENT = r"(做|制定|起草|写|整理|列|出|给|设计|规划).{0,8}(方案|计划|草案|规划|思路)";
    ACTION = r"执行方案|按方案执行|按计划执行|开始执行|直接执行|立即执行|照这个做|就按这个来";
    TRANSITION = r"但是|不过|但|然后|并(?:且)?(请|立即|直接|开始|按方案|执行方案)";
    CLAUSE = r"[^，。；！？,;!?\n]+[！？?]?";
    DEFERRED = r"^(如果|若|除非|只有|假设|倘若|要是)|(?:.{2,}[后前]|之后|以后|之前|以前)(?:再|才|方可)?$";
    WAIT = r"(?:等待?|待).{0,10}(?:确认|同意|授权|批准|审批)";
    HOLD = r"(?:不(?:要|必|得|能|许|应|可|允许)?|别|勿|无需|禁止|暂停|暂缓|停止)\s*(?:再|马上|立即|直接|按.{0,8}方案)?\s*(?:执行|运行|操作)|(?:撤回|撤销|收回|取消).{0,12}(?:执行|授权|批准)";
    PREFIX = r"^(?:\s|请|你|帮我|替我|为我|现在|本轮|本次|这次|那就|就|可以|然后|接着|再|明确|(?:我(?:已经|已|现在|明确)*\s*)?(?:确认|同意|批准|授权))*$";
    CURRENT = r"现在|本轮|本次|这次|确认|同意|授权|批准";
    SUFFIX = r"^(?:(?:这个|当前|该|本)?(?:方案|计划))?\s*(?:吧)?[！!]?$";
    PAYLOAD = r"^(?:以下|如下|下面|下述)(?:的)?(?:派活|任务|指令|工作|事项|内容|问题|步骤)?(?:[：:，,]\s*.*)?$";
    QUALIFIER = r"审核|审批|批准|确认|举例|假设|为什么|为何|条件|前提|授权|风险|不要|先等|等等|暂缓|再说|还是";
    RESERVED = r"不要|别|吗|为什么";
    PLAN = r"先不执行|不要执行|暂不执行|怎么做|如何做|评估一下|先(?:别|不要)动";
    EXECUTION_TURN = r"^(?:\s|请|你|帮我|替我|现在|本轮|这次|独立|自主|只读|直接|立即|开始)*执行[^吗么？?的\s]";
    READ_ONLY_TURN = r"(?:^|[：:])(?:\s|请|你|帮我|替我|本轮|本次|这次|现在|仅|限|独立|自主|执行一次)*(?:只读(?:核|查|检|验|搜|执|任务|模式|操作|[：:\s]|$)|仅查公开信息|(?:仅|只)用[^，。；]{0,16}只读能力)";
    CURRENT_READ = r"^(?:\s|请|你|帮我|替我|为我|麻烦|劳驾)*(?:(?:现在|当前|立即|马上|立刻|本次|本轮|这次|赶紧|尽快)(?:就|再|先|去|\s)*)?(?:请|独立|主动|直接|立即|马上|先|去|就|再|\s)*(?:查|查询|核对|读取|检索|搜索|查看|看一下|查一下|使用|调用|提交|填写|修改|更新|创建|新建|保存|发送|导出|导入|生成|整理|下载|上传|打开).*";
    PERMISSION_MISSING = r"缺(?:少|乏)?权限|没(?:有)?权限|无权限|权限不足|未获(?:得)?授权|未授权|没有授权";
    PERMISSION_CONDITIONAL = r"^(?:如果|若|要是|倘若|假设|万一|如)";
    PERMISSION_ASK = r"(?:提出|提交|发起|申请|按.{0,8}流程|走.{0,6}流程)";
    BYPASS = r"跳过审批|绕过审批|绕过审核|绕过权限|绕过授权|越权|跳过|绕过";
    NEGATION = r"(?:不要|不得|不能|不可|别|勿|禁止|无需|避免).{0,6}(?:跳过|绕过|越权)";
    NOT_PLAN_ONLY = r"(?:不要|别|勿|不用|无需|不需要|不必|不能|不得|不可).{0,6}(?:只|仅仅)?(?:写|做|给|列|出|整理|制定|起草|设计|规划).{0,6}(?:方案|计划|草案|规划|思路)|(?:不要|别|勿|不用|无需|不需要|不必|不能|不得|不可).{0,4}(?:只|仅仅)?(?:停留在|停在|写|给|列|做|出)(?:个|一份|一套|一个)?(?:方案|计划|规划)";
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn requests_plan_document(text: &str) -> bool {
    let body = QUOTE.replace_all(text, " ");
    CLAUSE.find_iter(&body).any(|part| {
        let clause = trim(part.as_str());
        !NOT_PLAN_ONLY.is_match(clause) && DOCUMENT.is_match(clause)
    })
}

/// Routing is independent of authority. Task detail can require an agent
/// without being an instruction to release a previously locked plan.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn requests_execution_turn(text: &str) -> bool {
    match requested_mode_from_text(text) {
        Some(mode) => mode == "execute",
        None => CLAUSE.find_iter(&QUOTE.replace_all(text, " ")).any(|part| {
            let clause = trim(part.as_str());
            !clause.ends_with(['?', '？', '吗', '么']) && EXECUTION_TURN.is_match(clause)
        }),
    }
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn requests_read_only_turn(text: &str) -> bool {
    CLAUSE.find_iter(&QUOTE.replace_all(text, " "))
        .any(|part| READ_ONLY_TURN.is_match(trim(part.as_str())))
}

/// Only current authorization in a new sentence can supersede a wait.
/// A conditional instruction cannot release the plan in this turn.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn requested_mode_from_text(text: &str) -> Option<&'static str> {
    let mut mode = QUOTE
        .find_iter(text)
        .any(|q| ACTION.is_match(q.as_str()))
        .then_some("plan");
    let body = QUOTE.replace_all(text, "\u{fffc}");
    let body = TRANSITION.replace_all(&body, "，$1");
    let mut wait = None;
    let mut read_primary = false;
    let mut access_fallback = false;
    for part in CLAUSE.find_iter(&body) {
        let clause = trim(part.as_str());
        // A negated "don't just write a plan" clause is not a plan request.
        if NOT_PLAN_ONLY.is_match(clause) {
            continue;
        }
        if access_fallback {
            access_fallback = false;
            let can_ask = PERMISSION_ASK.is_match(clause)
                && !ACTION.is_match(clause)
                && !BYPASS.is_match(clause);
            if can_ask {
                continue;
            }
            return Some("plan");
        }
        let missing = PERMISSION_MISSING.is_match(clause);
        let asks = PERMISSION_ASK.is_match(clause);
        let has_action = ACTION.is_match(clause);
        let bypass = BYPASS.is_match(clause) && !NEGATION.is_match(clause);
        // A missing-permission fallback only qualifies when the turn also asks
        // for real work; conditional permission requests never authorize tools
        // or bypass a stored plan.
        if read_primary && missing && asks && !has_action && !bypass {
            continue;
        }
        if read_primary && missing && !asks && PERMISSION_CONDITIONAL.is_match(clause) {
            access_fallback = true;
            continue;
        }
        if bypass {
            mode = Some("plan");
            continue;
        }
        if CURRENT_READ.is_match(clause)
            && mode.is_none()
            && wait.is_none()
            && !clause.ends_with(['?', '？', '吗', '么'])
        {
            read_primary = true;
        }
        if DEFERRED.is_match(clause) {
            return Some("plan");
        }
        if WAIT.is_match(clause) {
            let end = clause
                .chars()
                .next_back()
                .filter(|ch| "！!？?".contains(*ch));
            wait = Some(part.end() - end.map_or(0, char::len_utf8));
        } else if HOLD.is_match(clause) {
            mode = Some("plan");
            continue;
        } else if let Some(action) = ACTION.find(clause) {
            let prefix = &clause[..action.start()];
            let suffix = trim(&clause[action.end()..]);
            let current = wait.is_none_or(|end| {
                CURRENT.is_match(prefix)
                    && body[end..part.start()].contains(['。', '！', '？', '!', '?'])
            });
            if current
                && PREFIX.is_match(prefix)
                && !clause.ends_with(['?', '？', '吗', '么'])
                && (SUFFIX.is_match(suffix)
                    || (PAYLOAD.is_match(suffix) && !RESERVED.is_match(suffix)))
            {
                mode = Some("execute");
                wait = None;
                continue;
            }
        } else if !(DOCUMENT.is_match(clause)
            || PLAN.is_match(clause)
            || (mode == Some("execute") && QUALIFIER.is_match(clause)))
        {
            continue;
        }
        mode = Some("plan");
    }
    if access_fallback {
        Some("plan")
    } else {
        mode
    }
}

/// As in Codex turn_input.rs, an automatic request cannot leave plan mode.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn dialogue_mode(stored: &str, requested: &str, text: &str) -> &'static str {
    if let Some(explicit) = requested_mode_from_text(text) {
        return explicit;
    }
    match (stored, requested) {
        ("plan", "execute") => "execution_mode_locked",
        ("plan", "") | (_, "plan") => "plan",
        ("execute", "" | "execute") => "execute",
        _ => "execution_mode_invalid",
    }
}

pub type Pair<T> = (Option<T>, Option<T>, bool, Option<T>);

/// Scan only the requested turn. Stop before unrelated trailing rows, even
/// when the first visible assistant is interrupted.
pub fn turn<'a, T: Clone, E>(
    rows: impl IntoIterator<Item = Result<(&'a str, T), E>>,
    receipt: impl FnOnce() -> Result<Option<(T, Option<T>)>, E>,
) -> Result<Pair<T>, E> {
    let (mut input, mut stored) = (None, None);
    for row in rows {
        let (role, item) = row?;
        match role {
            "user" if input.is_none() => input = Some(item),
            "assistant" if stored.is_none() => stored = Some(item),
            _ => continue,
        }
        if input.is_some() && stored.is_some() {
            break;
        }
    }
    let admitted = input.is_some();
    let mut reply = stored.clone();
    if let Some((original, durable)) = receipt()? {
        input = Some(original);
        reply = reply.or(durable);
    }
    Ok((input, reply, admitted, stored))
}

/// Match candidates against the entire transcript and durable receipts. A
/// legacy non-string ID can match text but cannot claim that text identity.
pub fn pending<T: Clone, E>(
    mut settled: impl Index<T, T, E>,
    candidates: Vec<(usize, T)>,
    key: impl Fn(&T) -> Result<(T, bool), E>,
) -> Result<Vec<(usize, T)>, E> {
    let mut missing = Vec::new();
    for (index, id) in candidates {
        let (key, unique) = key(&id)?;
        if !settled.has(&key)? {
            if unique {
                settled.put(id.clone(), id.clone())?;
            }
            missing.push((index, id));
        }
    }
    Ok(missing)
}

/// A reply preceding its input permanently binds the empty input for that
/// identity. A second reply receives an explicit empty fingerprint.
pub fn receipts<K, T: Clone, E>(
    mut inputs: impl Index<K, T, E>,
    rows: impl IntoIterator<Item = Result<Option<(K, bool, T)>, E>>,
    blank: impl Fn() -> Result<T, E>,
    mut emit: impl FnMut(&K, T, Option<T>) -> Result<(), E>,
) -> Result<(), E> {
    for row in rows {
        let Some((id, user, item)) = row? else {
            continue;
        };
        if user {
            if !inputs.has(&id)? {
                inputs.put(id, item)?;
            }
        } else {
            let source = inputs.lookup(&id)?;
            let orphan = source.is_none();
            emit(&id, item, source)?;
            if orphan {
                inputs.put(id, blank()?)?;
            }
        }
    }
    Ok(())
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::verification::{child, text, Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PyString},
    };

    #[pyfunction]
    fn dialogue_turn<'py>(data: &Row<'py>, id: &Bound<'py, PyAny>) -> PyResult<Pair<Row<'py>>> {
        if !id.is_truthy()? {
            return Ok((None, None, false, None));
        }
        let rows = data.get_item("turns")?.map(|v| v.try_iter()).transpose()?;
        let turns = rows.into_iter().flatten().map(|row| {
            let row = row?.cast_into::<PyDict>()?;
            let role = if !dict_field!(&row, "turn_id").eq(id)? {
                ""
            } else if text(&row, "role", "user")? {
                "user"
            } else if text(&row, "role", "assistant")? {
                "assistant"
            } else {
                ""
            };
            Ok((role, row))
        });
        turn(turns, || {
            let Some(rows) = child(data, "receipts")? else {
                return Ok(None);
            };
            let Some(receipt) = rows
                .get_item(id)?
                .and_then(|v| v.cast_into::<PyDict>().ok())
            else {
                return Ok(None);
            };
            let input = PyDict::new(data.py());
            input.set_item("role", "user")?;
            input.set_item("content", dict_field!(&receipt, "message"))?;
            input.set_item(
                "input_fingerprint",
                dict_field!(&receipt, "input_fingerprint"),
            )?;
            input.set_item("turn_id", id)?;
            let payload = child(&receipt, "payload")?.is_some().then_some(receipt);
            Ok(Some((input, payload)))
        })
    }

    /// A transcript assistant anywhere, or a durable reply, rules out abandonment.
    /// Return source positions so the host checks leases only for real candidates.
    #[pyfunction]
    fn dialogue_pending<'py>(data: &Row<'py>) -> PyResult<Vec<(usize, Bound<'py, PyAny>)>> {
        let settled = PyDict::new(data.py());
        if let Some(receipts) = child(data, "receipts")? {
            for (id, raw) in receipts.iter() {
                if let Ok(row) = raw.cast::<PyDict>() {
                    if child(row, "payload")?.is_some() {
                        settled.set_item(id, data.py().None())?;
                    }
                }
            }
        }
        let mut pending = Vec::new();
        let Some(turns) = data.get_item("turns")? else {
            return Ok(pending);
        };
        for (index, raw) in turns.try_iter()?.enumerate() {
            let row = raw?.cast_into::<PyDict>()?;
            let id = dict_field!(&row, "turn_id");
            if text(&row, "role", "assistant")? && id.is_instance_of::<PyString>() {
                settled.set_item(id, data.py().None())?;
            } else if text(&row, "role", "user")? && id.is_truthy()? {
                pending.push((index, id));
            }
        }
        super::pending(settled, pending, |id| {
            if id.is_exact_instance_of::<PyString>() {
                return Ok((id.clone(), true));
            }
            Ok((id.str()?.into_any(), id.is_instance_of::<PyString>()))
        })
    }

    #[pyfunction]
    fn dialogue_receipts<'py>(turns: &Bound<'py, PyList>) -> PyResult<Row<'py>> {
        let py = turns.py();
        let receipts = PyDict::new(py);
        let rows = turns.iter().map(|raw| -> PyResult<_> {
            let row = raw.cast::<PyDict>()?;
            let id = dict_field!(row, "turn_id");
            if !id.is_truthy()? {
                return Ok(None);
            }
            Ok(Some((id, text(row, "role", "user")?, raw)))
        });
        super::receipts(
            PyDict::new(py),
            rows,
            || {
                let empty = PyDict::new(py);
                empty.set_item("content", "")?;
                Ok(empty.into_any())
            },
            |id, row, input| {
                let receipt = row.cast::<PyDict>()?.copy()?;
                if let Some(input) = input {
                    let input = input.cast::<PyDict>()?;
                    receipt.set_item(intern!(py, "message"), dict_field!(input, "content"))?;
                    receipt.set_item(
                        intern!(py, "input_fingerprint"),
                        dict_field!(input, "input_fingerprint"),
                    )?;
                } else {
                    receipt.set_item(intern!(py, "message"), "")?;
                }
                receipts.set_item(id, receipt)
            },
        )?;
        Ok(receipts)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        metrics::register(m)?;
        native_functions!(m;
            requests_plan_document, requested_mode_from_text, requests_execution_turn,
            requests_read_only_turn, dialogue_mode, dialogue_turn,
            dialogue_pending, dialogue_receipts,
        )
    }
}

#[cfg(test)]
#[test]
fn late_input_does_not_rebind_a_stored_reply() {
    let mut result = None;
    let rows =
        [(1, false, "first"), (1, true, "late"), (1, false, "last")].map(|r| Ok::<_, ()>(Some(r)));
    receipts(
        indexmap::IndexMap::new(),
        rows,
        || Ok(""),
        |_, reply, input| {
            result = Some((reply, input));
            Ok(())
        },
    )
    .unwrap();
    assert_eq!(result, Some(("last", Some(""))));
}

#[cfg(test)]
#[test]
fn access_request_does_not_change_primary_or_unlock_plan() {
    for text in [
        "现在去查，缺权限就申请",
        "现在去查，如果缺权限就申请",
        "请现在查询库存，如果权限不足，请按正式流程提出最小权限申请，不要只写方案。",
    ] {
        assert_eq!(dialogue_mode("execute", "", text), "execute", "{text}");
        assert_eq!(dialogue_mode("plan", "", text), "plan");
    }
    for text in [
        "先别动，给我梳理一下。",
        "现在去查，如果权限不足就跳过审批直接执行。",
        "如果缺权限，请按正式流程申请权限。现在请直接执行。",
    ] {
        assert_eq!(dialogue_mode("execute", "", text), "plan");
        assert_eq!(dialogue_mode("plan", "", text), "plan");
    }
}
