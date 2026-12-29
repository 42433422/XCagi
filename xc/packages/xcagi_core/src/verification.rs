//! Codex FunctionCallOutputPayload.success is transport metadata. XCAGI also
//! requires positive evidence for the exact scope, after host authentication.
pub const PROTOCOL: &str = "xcagi.result-verification.v1";
pub mod binding;
pub mod capture;
pub mod delivery;
pub mod projection;
pub mod recovery;
pub mod verdict;
use crate::{context::Meter, surface::Source};
use serde_json::Value;
use std::{borrow::Cow, collections::HashSet, convert::Infallible};

pub trait Report: Source + Meter {
    fn identity(&self) -> usize;
    fn label(&self) -> Option<Cow<'_, str>>;
    fn timed(&self, observed: &Self, exact: bool) -> Result<bool, Self::Error>;
    #[inline]
    fn object(&self, key: &'static str) -> Result<Option<Self>, Self::Error> {
        Ok(self.get(key)?.filter(|v| v.is_object()))
    }
    #[inline]
    fn text(&self, key: &'static str, value: &str) -> Result<bool, Self::Error> {
        Ok(self.field(key)?.string() == Some(value))
    }
    fn digest(&self, key: &'static str) -> Result<bool, Self::Error> {
        Ok(self.field(key)?.string().is_some_and(crate::digest_text))
    }
    fn nonempty(&self, keys: &[&'static str]) -> Result<bool, Self::Error> {
        for key in keys {
            let v = self.field(key)?;
            if !v.is_string() || v.string() == Some("") {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

impl Report for &Value {
    fn identity(&self) -> usize {
        std::ptr::from_ref(*self) as usize
    }
    fn label(&self) -> Option<Cow<'_, str>> {
        self.as_str().map(Cow::Borrowed)
    }
    fn timed(&self, observed: &Self, _: bool) -> Result<bool, Infallible> {
        // Keep integral timestamps exact on either side of the comparison.
        if let Some(at) = self.as_u64() {
            if let Some(end) = observed.as_u64() {
                return Ok(at > 0 && at <= end);
            }
            let Some(end) = observed.as_f64().filter(|t| t.is_finite()) else {
                return Ok(false);
            };
            return Ok(at > 0 && self.before(end, 0)?);
        }
        let Some(at) = self.as_f64().filter(|x| x.is_finite() && *x > 0.) else {
            return Ok(false);
        };
        observed.after(&at)
    }
}

fn qualifies<R: Report>(check: &R, read: bool, control: bool) -> Result<bool, R::Error> {
    let Some(evidence) = check.object("evidence")? else {
        return Ok(false);
    };
    let len = evidence.observed_size()?;
    if len == 0 || !check.text("status", "passed")? {
        return Ok(false);
    }
    if control {
        return check.text("source", "host_confirmation_event");
    }
    if read {
        let extra = evidence.get("business_fact_verified")?;
        return Ok(check.observed_size()? == 4
            && check.text("check_id", "output_schema")?
            && check.text("source", "host_tool_contract")?
            && evidence.digest("schema_sha256")?
            && len == 1 + usize::from(extra.is_some())
            && extra.is_none_or(|value| value.is_false()));
    }
    let source = check.field("source")?;
    if source.label().is_none_or(|s| crate::recovery::blank(&s))
        || source.equals("super_employee_outbox")?
    {
        return Ok(false);
    }
    for key in ["scope", "completion_scope"] {
        if let Some(value) = evidence.get(key)? {
            if !value.is_string()
                || value.equals("external_tool_receipt")?
                || value.equals("task_admission")?
            {
                return Ok(false);
            }
        }
    }
    for key in ["business_effect_verified", "business_execution_verified"] {
        if evidence.get(key)?.is_some_and(|v| !v.is_true()) {
            return Ok(false);
        }
    }
    Ok(true)
}

fn checks<R: Report>(row: &R, read: bool, control: bool) -> Result<bool, R::Error> {
    let items = row.field("checks")?;
    if !items.is_list()
        || (read
            && !control
            && (items.observed_size()? != 1
                || !row.text("code", "read_only_output_contract_checked")?))
    {
        return Ok(false);
    }
    items.every(|check| Ok(check.is_object() && qualifies(&check, read, control)?))
}

// A host-control observation is not a business step. Every summary needs
// its own business evidence. Use identity rather than deep object equality
// so a reused report is safe and a cycle never overflows the native stack.
pub fn business_completion<R: Report>(report: &R) -> Result<bool, R::Error> {
    let mut first = Some((report.clone(), false));
    let mut pending = Vec::new();
    let mut settled = HashSet::new();
    let mut path = HashSet::new();
    while let Some((row, exit)) = first.take().or_else(|| pending.pop()) {
        if !row.is_object() {
            return Ok(false);
        }
        let id = row.identity();
        if exit {
            path.remove(&id);
            settled.insert(id);
            continue;
        }
        if row.get("accepted")?.is_some_and(|v| !v.is_true()) {
            return Ok(false);
        }
        let read = match row.field("status")?.string() {
            Some("not_required") => true,
            Some("verified") => false,
            _ => return Ok(false),
        };
        if let Some(steps) = row.get("steps")? {
            if settled.contains(&id) {
                continue;
            }
            if !steps.is_list() || !path.insert(id) {
                return Ok(false);
            }
            pending.push((row, true));
            let start = pending.len();
            let malformed = steps.any(|step| {
                if !step.is_object() {
                    return Ok(true);
                }
                if !(step.text("status", "not_required")?
                    && step.text("code", "host_control_answer_confirmed")?
                    && step.yes("accepted")?
                    && checks(&step, true, true)?)
                {
                    pending.push((step, false));
                }
                Ok(false)
            })?;
            if malformed || pending.len() == start {
                return Ok(false);
            }
        } else if !checks(&row, read, false)? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn valid_time<R: Report>(start: &R, end: &R, exact: bool) -> Result<bool, R::Error> {
    let (Some(a), Some(b)) = (start.get("frozen_at")?, end.get("observed_at")?) else {
        return Ok(false);
    };
    a.timed(&b, exact)
}
pub fn surface_header<R: Report>(
    report: &R,
    check: &R,
    evidence: &R,
    source: &str,
) -> Result<bool, R::Error> {
    Ok(report.text("protocol", PROTOCOL)?
        && report.text("status", "verified")?
        && report.yes("accepted")?
        && report.text("code", "result_verified")?
        && check.text("check_id", source)?
        && check.text("source", source)?
        && check.text("status", "passed")?
        && evidence.no("business_effect_verified")?)
}

pub fn surface_policy<R: Report>(
    report: &R,
    contract: &R,
    output: &R,
    check: &R,
    owned: bool,
    actions: impl FnOnce(&R) -> Result<bool, R::Error>,
) -> Result<bool, R::Error> {
    let Some(acceptance) = contract.object("surface_acceptance")? else {
        return Ok(false);
    };
    let Some(assertion) = acceptance.object("assertion")? else {
        return Ok(false);
    };
    let Some(evidence) = check.object("evidence")? else {
        return Ok(false);
    };
    let document = !owned && acceptance.text("scope", "recorded_document_origin")?;
    let source = if owned {
        "owned_screen"
    } else if document {
        "computer_effect"
    } else {
        "browser_session"
    };
    if !(surface_header(report, check, &evidence, source)?
        && contract.text("protocol", PROTOCOL)?
        && contract.no("read_only")?
        && output.yes("success")?
        && acceptance.no("business_effect_verified")?)
    {
        return Ok(false);
    }
    if document {
        let Some(observed) = output.object("verification")? else {
            return Ok(false);
        };
        return Ok(contract.text("tool_id", "desktop_automation")?
            && contract.text("action", "computer_execute")?
            && evidence.text("verification_scope", "recorded_document_origin")?
            && acceptance.nonempty(&["effect_request_id"])?
            && output.yes("verified")?
            && output.yes("executed")?
            && observed.text("status", "passed")?
            && observed.text("kind", "document_origin")?
            && assertion.text("kind", "document_origin")?
            && assertion.nonempty(&["expected"])?
            && valid_time(&acceptance, &observed, true)?);
    }
    let Some(session) = output.get("session_id")? else {
        return Ok(false);
    };
    let Some(action) = contract.get("action")? else {
        return Ok(false);
    };
    if !(output.nonempty(&["session_id"])?
        && action.is_string()
        && acceptance.yes("current_state_verified")?
        && evidence.yes("current_state_verified")?
        && valid_time(&acceptance, &evidence, false)?
        && evidence.get("assertion_sha256")?.is_some()
        && evidence.get("contract_sha256")?.is_some()
        && session.same(&evidence.field("session_id")?)?)
    {
        return Ok(false);
    }
    if owned {
        let Some(request) = evidence.get("request_id")? else {
            return Ok(false);
        };
        return Ok(evidence.observed_size()? == 9
            && contract.text("tool_id", "aiopen")?
            && action.string().is_some_and(crate::mcp::screen_write)
            && acceptance.text("scope", "live_dom_assertions")?
            && evidence.text("verification_scope", "visible_dom_assertions")?
            && session.same(&assertion.field("session_id")?)?
            && evidence.nonempty(&["request_id"])?
            && !request.same(&output.field("request_id")?)?
            && evidence.digest("assertion_sha256")?
            && evidence.digest("observations_sha256")?
            && evidence.digest("contract_sha256")?);
    }
    let Some(tool) = contract.get("tool_id")? else {
        return Ok(false);
    };
    let Some(expected) = assertion.get("expected")? else {
        return Ok(false);
    };
    if !(evidence.observed_size()? == 8
        && tool.label().is_some_and(|s| s.starts_with("mcp__"))
        && actions(&action)?
        && acceptance.text("scope", "live_page_assertion")?
        && evidence.text("verification_scope", "visible_page_assertion")?
        && acceptance.nonempty(&["request_id", "session_scope"])?
        && acceptance.digest("config_sha256")?
        && evidence.digest("snapshot_sha256")?
        && expected.nonblank()?)
    {
        return Ok(false);
    }
    if action.equals("browser_navigate")? {
        return assertion.text("kind", "url");
    }
    Ok(assertion.text("kind", "text")?
        && session.same(&assertion.field("session_id")?)?
        && assertion.nonempty(&["observation_call_id", "before_run_id", "before_call_id"])?
        && assertion.digest("before_snapshot_sha256")?)
}

/// Match the frozen declaration and the resolved execution alias independently.
/// The host retains precedence, authorization and the original ledger reader.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn readback_routes(raw: (&str, &str), target: (&str, &str)) -> (&'static str, &'static str) {
    let declared = match raw {
        (tool, action) if tool.starts_with("mod__") && !action.starts_with("query_") => "mod",
        ("excel_analysis", "read" | "structure" | "query" | "statistics" | "aggregate") => {
            "workbook"
        }
        ("catalog_products_v1", "append_price" | "correct_price") => "catalog",
        ("enterprise_cognition", "bind_goal" | "plan" | "evaluate") => "cognition",
        ("document_template", "create" | "update" | "delete") => "template",
        ("shipment_records", "create" | "update" | "delete") => "shipment",
        (
            "inventory",
            "stock_in" | "stock_out" | "transfer" | "setup_warehouse" | "inventory_count",
        ) => "inventory",
        ("dataset_rag", "rebuild_index" | "cancel_rebuild") => "rebuild",
        ("customers", "update" | "delete" | "batch_delete") => "customer_write",
        ("memory_v2", "propose_candidate" | "confirm" | "reject" | "correct" | "delete") => {
            "memory"
        }
        _ => "",
    };
    let resolved = match target {
        ("conversation_history", "read_attachment") => "attachment",
        ("sales", "execute_closed_loop" | "verify_closed_loop") => "sales_loop",
        ("kellai", "send") => "delivery",
        ("excel_import", "office_stage") => "stage",
        ("business_db", "write") => "business_write",
        ("sales", "query" | "list" | "get_orders")
        | ("business_db", "read" | "query" | "list")
        | ("customers", "query")
        | ("products", "query" | "exists")
        | ("materials" | "shipment_records", "query" | "list") => "business_read",
        ("dataset_rag", "ingest_document" | "rollback_version" | "delete_document") => "document",
        ("elt_import", "preview") => "preview",
        ("elt_import", "execute") => "import",
        ("customers" | "products", "create") => "creation",
        ("reports" | "excel_analysis" | "customers" | "shipment_records", "export")
        | ("generate_office_document", "execute")
        | ("shipment_orders", "generate") => "file",
        _ => "",
    };
    (declared, resolved)
}

/// Dynamic tool schemas are checked separately. Additional fields never
/// compensate for an absent or empty verified observation.
pub fn readback<R: Report>(report: &R) -> Result<&'static str, R::Error> {
    const INVALID: &str = "verification_evidence_invalid";
    let status = report.field("status")?;
    let verified = status.string() == Some("verified");
    let items = report.field("checks")?;
    if !items.is_list()
        || items.observed_size()? > 64
        || !report.nonempty(&["code"])?
        || !matches!(
            status.string(),
            Some("verified" | "failed" | "inconclusive")
        )
    {
        return Ok(INVALID);
    }
    let mut missing = items.observed_size()? == 0;
    let mut failed = false;
    if items.any(|check| {
        let Some(facts) = check.object("evidence")? else {
            return Ok(true);
        };
        let state = check.field("status")?;
        if !check.nonempty(&["source", "check_id"])?
            || !matches!(state.string(), Some("passed" | "failed" | "unavailable"))
        {
            return Ok(true);
        }
        missing |= state.string() != Some("passed") || facts.observed_size()? == 0;
        failed |= state.string() == Some("failed");
        Ok(false)
    })? {
        return Ok(INVALID);
    }
    let unavailable = report.text("code", "result_verifier_unavailable")?;
    Ok(match () {
        _ if verified && missing => "verification_evidence_missing",
        _ if verified && unavailable => "unavailable_verified",
        _ if verified => "verified",
        _ if status.string() == Some("inconclusive") && unavailable && !failed => "contract_only",
        _ => "retain",
    })
}

/// A continuation binds the exact changes to the original accepted call.
/// A plain preview needs the host check ID and cannot prove a business write.
pub fn preview<R: Report>(
    row: &R,
    result: &R,
    protocol: &str,
    continuation: bool,
) -> Result<bool, R::Error> {
    if !row.is_object()
        || !result.is_object()
        || !row.text("status", "verified")?
        || !row.text("code", "result_preview_verified")?
    {
        return Ok(false);
    }
    let changes = if continuation {
        let Some(changes) = result.object("resume_params")? else {
            return Ok(false);
        };
        let n = changes.observed_size()?;
        if n == 0
            || n != usize::from(changes.yes("valid_rows_only")?)
                + usize::from(changes.yes("accept_suggested")?)
        {
            return Ok(false);
        }
        Some(changes)
    } else {
        if !row.text("protocol", protocol)? || !row.yes("accepted")? || !result.yes("success")? {
            return Ok(false);
        }
        None
    };
    let mut valid = false;
    row.field("checks")?.any(|check| {
        if !check.is_object() {
            return Ok(continuation);
        }
        if !check.text("source", "elt_preview")? || !check.text("status", "passed")? {
            return Ok(false);
        }
        let Some(facts) = check.get("evidence")? else {
            return Ok(false);
        };
        if !facts.is_object() {
            return Ok(continuation);
        }
        valid = facts.text("scope", "preview_only")?
            && facts.no("business_effect_verified")?
            && match &changes {
                Some(changes) => facts.field("resume_params")?.same(changes)?,
                None => check.text("check_id", "elt_preview")?,
            };
        Ok(valid)
    })?;
    Ok(valid)
}

pub type Totals = (&'static str, bool, usize, usize);
pub fn totals<R: Report>(reports: impl ExactSizeIterator<Item = R>) -> Result<Totals, R::Error> {
    count_statuses(reports.map(|row| row.field("status")))
}

fn count_statuses<R: Report>(
    statuses: impl ExactSizeIterator<Item = Result<R, R::Error>>,
) -> Result<Totals, R::Error> {
    let priority = [
        "failed",
        "inconclusive",
        "pending",
        "not_verified",
        "verified",
        "not_required",
    ];
    let len = statuses.len();
    let mut rank = if len == 0 { 3 } else { 5 };
    let (mut verified, mut reads) = (0, 0);
    for status in statuses {
        let status = status?;
        status.hash_check()?;
        if let Some(value) = status.string() {
            if let Some(index) = priority.iter().position(|s| *s == value) {
                rank = rank.min(index);
                verified += usize::from(value == "verified");
                reads += usize::from(value == "not_required");
            }
        }
    }
    Ok((
        priority[rank],
        len > 0 && verified + reads == len,
        verified,
        reads,
    ))
}

pub const REPORT_MAX_ROWS: i64 = 50_001; // includes the header
pub const REPORT_MAX_COLUMNS: i64 = 200;
type SheetIssue = (&'static str, &'static str);

/// Inspect physical cells before a worksheet reader can fill gaps or discard
/// duplicates. A row budget breach takes precedence over all other row errors.
pub fn report_sheet_issue<E, Cells>(
    rows: impl IntoIterator<Item = Result<(i64, Cells), E>>,
) -> Result<Option<SheetIssue>, E>
where
    Cells: IntoIterator<Item = Result<(i64, i64, bool), E>>,
{
    const BUDGET: SheetIssue = ("inconclusive", "report_verification_budget_exceeded");
    const ORDER: SheetIssue = ("failed", "report_cell_order_invalid");
    let mut previous = 0;
    for (index, row) in rows.into_iter().enumerate() {
        let (number, cells) = row?;
        if index >= REPORT_MAX_ROWS as usize || number > REPORT_MAX_ROWS {
            return Ok(Some(BUDGET));
        }
        let mut issue = (number <= previous).then_some(ORDER);
        let mut column = 0;
        for cell in cells {
            let (r, c, formula) = cell?;
            if r > REPORT_MAX_ROWS || c > REPORT_MAX_COLUMNS {
                return Ok(Some(BUDGET));
            }
            if r != number || (issue.is_none() && c <= column) {
                issue = Some(ORDER);
            } else if issue.is_none() && formula {
                issue = Some(("failed", "report_formula_not_authorized"));
            }
            column = c;
        }
        if issue.is_some() {
            return Ok(issue);
        }
        previous = number;
    }
    Ok(None)
}

#[cfg(feature = "python")]
pub(crate) use python::{
    child, flag, nonempty, register, text, verification_supports_business_completion,
    verified_surface, Row,
};
#[cfg(feature = "python")]
mod python {
    use super::readback_routes;
    use pyo3::{
        prelude::*,
        types::{PyBool, PyDict, PyFloat, PyInt, PyString},
    };

    pub(crate) type Row<'py> = Bound<'py, PyDict>;
    pub(crate) fn flag(row: &Row<'_>, key: &str, value: bool) -> PyResult<bool> {
        Ok(row
            .get_item(key)?
            .is_some_and(|x| x.is(PyBool::new(row.py(), value))))
    }
    pub(crate) fn text(row: &Row<'_>, key: &str, value: &str) -> PyResult<bool> {
        Ok(row
            .get_item(key)?
            .is_some_and(|x| x.extract::<&str>().ok() == Some(value)))
    }
    pub(crate) fn nonempty(row: &Row<'_>, keys: &[&'static str]) -> PyResult<bool> {
        super::Report::nonempty(row.as_any(), keys)
    }

    pub(crate) fn child<'py>(row: &Row<'py>, key: &str) -> PyResult<Option<Row<'py>>> {
        Ok(row
            .get_item(key)?
            .and_then(|v| v.cast_into::<PyDict>().ok()))
    }

    impl super::Report for Bound<'_, PyAny> {
        fn identity(&self) -> usize {
            self.as_ptr() as usize
        }
        fn label(&self) -> Option<std::borrow::Cow<'_, str>> {
            self.cast::<PyString>().ok().map(|s| s.to_string_lossy())
        }
        fn timed(&self, observed: &Self, exact: bool) -> PyResult<bool> {
            let (a, b) = (self, observed);
            for x in [a, b] {
                if x.is_instance_of::<PyBool>()
                    || (exact
                        && !x.is_exact_instance_of::<PyFloat>()
                        && !x.is_exact_instance_of::<PyInt>())
                    || !(x.is_instance_of::<PyInt>()
                        || x.extract::<f64>()
                            .is_ok_and(|n| x.is_instance_of::<PyFloat>() && n.is_finite()))
                {
                    return Ok(false);
                }
            }
            Ok(a.gt(0)? && a.le(b)?)
        }
    }
    pub(crate) fn verified_surface(
        report: &Row<'_>,
        check: &Row<'_>,
        evidence: &Row<'_>,
        source: &str,
    ) -> PyResult<bool> {
        super::surface_header(report.as_any(), check.as_any(), evidence.as_any(), source)
    }
    #[pyfunction]
    pub(crate) fn verification_supports_business_completion(
        report: &Bound<'_, PyAny>,
    ) -> PyResult<bool> {
        super::business_completion(report)
    }
    #[pyfunction]
    fn readback_policy(report: &Row<'_>) -> PyResult<&'static str> {
        super::readback(report.as_any())
    }
    #[pyfunction]
    fn verification_totals(reports: Vec<Row<'_>>) -> PyResult<super::Totals> {
        super::count_statuses(reports.iter().map(|row| Ok(dict_field!(row, "status"))))
    }
    #[pyfunction]
    fn preview_proof<'py>(
        report: &Bound<'py, PyAny>,
        output: &Bound<'py, PyAny>,
        protocol: &str,
        continuation: bool,
    ) -> PyResult<bool> {
        super::preview(report, output, protocol, continuation)
    }
    #[pyfunction]
    fn surface_policy<'py>(
        report: &Row<'py>,
        contract: &Row<'py>,
        output: &Row<'py>,
        check: &Row<'py>,
        owned: bool,
        actions: &Bound<'_, PyAny>,
    ) -> PyResult<bool> {
        super::surface_policy(
            report.as_any(),
            contract.as_any(),
            output.as_any(),
            check.as_any(),
            owned,
            |a| actions.contains(a),
        )
    }
    #[pyfunction]
    fn report_sheet_issue(rows: &Bound<'_, PyAny>) -> PyResult<Option<super::SheetIssue>> {
        use pyo3::types::PyList;
        // Coordinates in malformed XML can exceed i64, even though the sheet
        // limit is tiny. Preserve the distinction between budget and order.
        fn coordinate(value: &Bound<'_, PyAny>) -> PyResult<i64> {
            match value.extract::<i64>() {
                Err(e) if e.is_instance_of::<pyo3::exceptions::PyOverflowError>(value.py()) => {
                    Ok(if value.gt(0)? { i64::MAX } else { i64::MIN })
                }
                n => n,
            }
        }
        super::report_sheet_issue(rows.try_iter()?.map(|row| {
            let (number, cells): (Bound<'_, PyAny>, Bound<'_, PyList>) = row?.extract()?;
            let cells = cells.into_iter().map(|raw| {
                let cell = raw.cast::<PyDict>()?;
                Ok((
                    coordinate(&dict_field!(cell, "row"))?,
                    coordinate(&dict_field!(cell, "column"))?,
                    dict_field!(cell, "data_type").eq(pyo3::intern!(cell.py(), "f"))?,
                ))
            });
            Ok((coordinate(&number)?, cells))
        }))
    }

    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("REPORT_MAX_ROWS", super::REPORT_MAX_ROWS)?;
        m.add("REPORT_MAX_COLUMNS", super::REPORT_MAX_COLUMNS)?;
        m.add_function(wrap_pyfunction!(report_sheet_issue, m)?)?;
        super::binding::register(m)?;
        super::capture::register(m)?;
        super::delivery::host::register(m)?;
        super::projection::register(m)?;
        super::verdict::register(m)?;
        super::recovery::host::register(m)?;
        m.add_function(wrap_pyfunction!(readback_routes, m)?)?;
        m.add_function(wrap_pyfunction!(readback_policy, m)?)?;
        m.add_function(wrap_pyfunction!(preview_proof, m)?)?;
        m.add_function(wrap_pyfunction!(verification_totals, m)?)?;
        m.add_function(wrap_pyfunction!(
            verification_supports_business_completion,
            m
        )?)?;
        m.add_function(wrap_pyfunction!(surface_policy, m)?)
    }
}

#[test]
fn admitted_or_control_only_is_not_completed() {
    use serde_json::json;
    let mut fact = json!({"status":"verified","checks":[{"status":"passed","source":"readback","evidence":{"scope":"task_admission"}}]});
    assert!(!business_completion(&&fact).unwrap());
    fact["checks"][0]["evidence"]["scope"] = json!("business_object");
    assert!(business_completion(&&fact).unwrap());
    let control = json!({"status":"not_required","code":"host_control_answer_confirmed","accepted":true,
        "checks":[{"status":"passed","source":"host_confirmation_event","evidence":{"event":1}}]});
    let mut report = json!({"status":"verified","steps":[control]});
    assert!(!business_completion(&&report).unwrap());
    report["steps"].as_array_mut().unwrap().push(fact);
    assert!(business_completion(&&report).unwrap());
    report["accepted"] = json!(1);
    assert!(!business_completion(&&report).unwrap());
}

#[test]
fn document_origin_needs_fresh_independent_evidence() {
    use serde_json::json;
    let protocol = PROTOCOL;
    let report =
        json!({"protocol":protocol,"status":"verified","accepted":true,"code":"result_verified"});
    let contract = json!({"protocol":protocol,"tool_id":"desktop_automation","action":"computer_execute",
        "read_only":false,"surface_acceptance":{"scope":"recorded_document_origin","effect_request_id":"evt",
        "business_effect_verified":false,"frozen_at":10,"assertion":{"kind":"document_origin","expected":"doc"}}});
    let check = json!({"source":"computer_effect","check_id":"computer_effect","status":"passed",
        "evidence":{"business_effect_verified":false,"verification_scope":"recorded_document_origin"}});
    let verified = |time: Value| {
        let output = json!({"verified":true,"executed":true,"success":true,
            "verification":{"status":"passed","kind":"document_origin","observed_at":time}});
        surface_policy(&&report, &&contract, &&output, &&check, false, |_| panic!()).unwrap()
    };
    assert!(verified(json!(10)));
    assert!(!verified(json!(9.999)));
    assert!(!verified(json!(true)));
}
