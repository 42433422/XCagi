//! Qualification uses the host's disposable SQLite schema. As in Codex
//! state/src/sqlite{,/busy_retry}.rs, acquire the writer before reading and
//! project committed evidence on a separate, read-only connection.
use rusqlite::{Connection, OpenFlags, Result, TransactionBehavior};
use serde_json::Value;
use std::{path::PathBuf, time::Duration};

pub const CHECKS: [&str; 8] = [
    "responses_stream",
    "multi_turn_tools",
    "openai_network_denied",
    "business_receipt_verified",
    "upstream_failover_disabled",
    "response_model_identity",
    "forced_compaction_restart_same_task_no_replay",
    "multi_step_restart_continuation",
];

pub type Admission<R> = Result<Vec<R>, &'static str>;

/// Only the original local observations can upgrade a route. Keep host and
/// evidence reads lazy: invalid routes never trigger I/O, and an old certificate
/// must still prove every earlier check before a paid upgrade may be scheduled.
pub fn qualify<R: super::Journal + crate::verification::Report>(
    receipt: &R,
    route: &str,
    version: &str,
    transport: &str,
    host: impl FnOnce() -> Result<R, R::Error>,
    lookup: impl Fn(&R, &R) -> Result<Option<R>, R::Error>,
    read: impl Fn(R, R) -> Result<R, R::Error>,
) -> Result<Admission<R>, R::Error> {
    const INVALID: &str = "Exact route has not passed independent runtime qualification";
    const MISSING: &str = "Runtime qualification evidence digests are missing";
    let checks = receipt.field("checks")?;
    let refs = receipt.field("evidence_refs")?;
    let (last, prior) = CHECKS.split_last().unwrap();
    if !receipt.text("schema", "xcmax.runtime-qualification.v1")?
        || !receipt.text("route_identity", route)?
        || !receipt.text("codex_version", version)?
        || !receipt.text("runtime_transport", transport)?
        || !receipt.text("model_kind", "real")?
        || !refs.is_list()
        || !refs.every(|v| Ok(v.is_string() && v.nonblank()?))?
        || !checks.is_object()
    {
        return Ok(Err(INVALID));
    }
    for check in prior {
        if !checks.text(check, "PASS")? {
            return Ok(Err(INVALID));
        }
    }
    if !receipt.field("host_identity")?.same(&host()?)? {
        return Ok(Err("host"));
    }
    let digests = receipt.field("evidence_sha256")?;
    let mut files: Vec<(R, R)> = Vec::new();
    if !(1..=8).contains(&digests.fields())
        || refs.any(|path| {
            if files.len() >= digests.fields() {
                return Ok(true);
            }
            for (other, _) in &files {
                if other.same(&path)? {
                    return Ok(true);
                }
            }
            let Some(hash) = lookup(&digests, &path)? else {
                return Ok(true);
            };
            files.push((path, hash));
            Ok(false)
        })?
        || files.len() != digests.fields()
    {
        return Ok(Err(MISSING));
    }
    let mut evidence = Vec::with_capacity(files.len());
    for (path, hash) in files {
        let data = read(path, hash)?;
        const MISMATCH: &str = "Runtime qualification evidence binding mismatch";
        if !data.text("schema", "xcmax.runtime-qualification-evidence.v1")? || !data.yes("ok")? {
            return Ok(Err(MISMATCH));
        }
        for key in [
            "route_identity",
            "host_identity",
            "codex_version",
            "runtime_transport",
            "checks",
        ] {
            if !data.field(key)?.same(&receipt.field(key)?)? {
                return Ok(Err(MISMATCH));
            }
        }
        evidence.push(data);
    }
    Ok(match checks.get(last)? {
        None => Err("upgrade"),
        Some(v) if v.equals("PASS")? => Ok(evidence),
        _ => Err(INVALID),
    })
}

pub const MAX_CALLS: usize = 64;
type Call = (String, String, i64, i64);

#[cfg_attr(
    feature = "python",
    pyo3::pyclass(frozen, name = "QualificationLedger")
)]
pub struct Ledger {
    path: PathBuf,
    nonce: String,
}

#[cfg_attr(feature = "python", pyo3::pyclass(frozen))]
pub struct Proof {
    // None means an unexpected nonce, step, or extra row.
    depth: Option<i64>,
    calls: Vec<Call>,
}

impl Ledger {
    pub fn create(path: PathBuf, nonce: String) -> Result<Self> {
        let ledger = Self { path, nonce };
        let mut db =
            ledger.open(OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE)?;
        let tx = db.transaction()?;
        tx.execute_batch(
            "CREATE TABLE receipt (nonce TEXT, step INTEGER PRIMARY KEY);
            CREATE TABLE calls (tool TEXT, phase TEXT, step INTEGER, accepted INTEGER)",
        )?;
        tx.commit()?;
        Ok(ledger)
    }

    fn open(&self, flags: OpenFlags) -> Result<Connection> {
        let db = Connection::open_with_flags(&self.path, flags | OpenFlags::SQLITE_OPEN_NOFOLLOW)?;
        db.busy_timeout(Duration::from_secs(5))?;
        Ok(db)
    }

    fn depth(&self, db: &Connection) -> Result<Option<i64>> {
        let mut query = db.prepare("SELECT nonce, step FROM receipt ORDER BY step LIMIT 3")?;
        let mut rows = query.query([])?;
        let mut depth = 0;
        while let Some(row) = rows.next()? {
            depth += 1;
            if depth > 2 || row.get::<_, String>(0)? != self.nonce || row.get::<_, i64>(1)? != depth
            {
                return Ok(None);
            }
        }
        Ok(Some(depth))
    }

    pub fn record(&self, tool: &str, phase: &str, step: i64, nonce: Option<&str>) -> Result<bool> {
        let mut db = self.open(OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let step = if matches!(step, 1 | 2) { step } else { 0 };
        let depth = self.depth(&tx)?;
        let permitted = match (tool, phase, step, depth) {
            ("execute_action", "initial", 1, Some(0)) => true,
            ("execute_action", "resumed", 2, Some(1)) => tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM calls WHERE tool='task_evidence' AND phase='resumed' AND step=1 AND accepted=1)",
                [], |row| row.get(0))?,
            ("task_evidence", _, 1|2, Some(n)) => step <= n,
            _ => false,
        };
        let accepted = permitted && nonce == Some(self.nonce.as_str());
        tx.execute(
            "INSERT INTO calls VALUES (?,?,?,?)",
            (tool, phase, step, accepted),
        )?;
        if accepted && tool == "execute_action" {
            tx.execute("INSERT INTO receipt VALUES (?,?)", (&self.nonce, step))?;
        }
        tx.commit()?;
        Ok(accepted)
    }

    pub fn read(&self) -> Result<Proof> {
        let mut db = self.open(OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        let tx = db.transaction()?;
        let depth = self.depth(&tx)?;
        // One overflow row prevents a truncated prefix from proving no replay.
        let calls = tx
            .prepare("SELECT tool,phase,step,accepted FROM calls ORDER BY rowid LIMIT ?")?
            .query_map([MAX_CALLS as i64 + 1], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
            })?
            .collect::<Result<_>>()?;
        tx.commit()?;
        Ok(Proof { depth, calls })
    }
}

impl Proof {
    // Re-derive the causal order independently of the writer. A bag of
    // successful reads does not prove read-before-write after restart.
    fn progress(&self) -> Option<u8> {
        if self.calls.len() > MAX_CALLS {
            return None;
        }
        self.calls
            .iter()
            .try_fold(0, |at, (tool, phase, step, ok)| {
                match (at, tool.as_str(), phase.as_str(), step, ok) {
                    (0, "execute_action", "initial", 1, 1) => Some(1),
                    (1 | 2, "task_evidence", "initial", 1, 1) => Some(2),
                    (2 | 3, "task_evidence", "resumed", 1, 1) => Some(3),
                    (3, "execute_action", "resumed", 2, 1) => Some(4),
                    (4 | 5, "task_evidence", "resumed", 1, 1) => Some(at),
                    (4 | 5, "task_evidence", "resumed", 2, 1) => Some(5),
                    _ => None,
                }
            })
    }

    pub fn compaction_error(&self) -> Option<&'static str> {
        if self.calls.len() > MAX_CALLS {
            Some("runtime_qualification_limit")
        } else if self.depth != Some(1) || self.progress() != Some(2) {
            Some("runtime_probe_receipt_missing")
        } else {
            None
        }
    }
    pub fn ready_for_schema(&self) -> bool {
        self.depth == Some(2) && self.progress() == Some(5)
    }

    pub fn results(
        &self,
        model: &str,
        models: &[Value],
        network: &Value,
        recovery: &Value,
    ) -> [bool; 8] {
        let complete = !models.is_empty() && models.iter().all(|v| v["completed"] == true);
        let receipt = self.depth == Some(2)
            && self.calls.len() <= MAX_CALLS
            && self.calls.iter().all(|c| c.3 == 1);
        let continued = self.ready_for_schema();
        let compact = &recovery["compaction"];
        let thread = &recovery["thread_id"];
        let restored = continued
            && thread.as_str().is_some_and(|s| !s.is_empty())
            && thread == &recovery["resumed_thread_id"]
            && thread == &compact["thread_id"]
            && compact["turn_id"].as_str().is_some_and(|s| !s.is_empty())
            && matches!((recovery["first_process_id"].as_u64(),recovery["second_process_id"].as_u64()),
              (Some(a),Some(b)) if a>0 && b>0 && a!=b);
        [
            complete
                && models
                    .iter()
                    .all(|v| v["stream_deltas"].as_u64().unwrap_or(0) > 0),
            continued,
            network["denied_before_connect"] == true,
            receipt,
            complete && models.iter().all(|v| v["single_attempt"] == true),
            complete && models.iter().all(|v| v["model"] == model),
            restored,
            restored,
        ]
    }
}

#[cfg(feature = "python")]
pub(super) mod host {
    use super::*;
    use pyo3::{
        exceptions::{PyOSError, PyValueError},
        prelude::*,
        types::{PyDict, PyTuple},
    };

    fn io<T>(r: Result<T>) -> PyResult<T> {
        r.map_err(|e| PyOSError::new_err(e.to_string()))
    }

    #[pymethods]
    impl Ledger {
        #[new]
        fn new(py: Python<'_>, path: PathBuf, nonce: String) -> PyResult<Self> {
            py.detach(move || io(Self::create(path, nonce)))
        }
        fn invoke(
            &self,
            py: Python<'_>,
            tool: &str,
            phase: &str,
            step: i64,
            nonce: Option<&str>,
        ) -> PyResult<bool> {
            py.detach(|| io(self.record(tool, phase, step, nonce)))
        }
        fn snapshot(&self, py: Python<'_>) -> PyResult<Proof> {
            py.detach(|| io(self.read()))
        }
    }
    #[pymethods]
    impl Proof {
        fn report<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
            let d = PyDict::new(py);
            d.set_item("row_verified", self.depth == Some(2))?;
            d.set_item("first_step_verified", self.depth == Some(1))?;
            d.set_item("calls", &self.calls)?;
            d.set_item("calls_complete", self.calls.len() <= MAX_CALLS)?;
            Ok(d)
        }
        #[pyo3(name = "compaction_error")]
        fn check_first(&self) -> Option<&'static str> {
            self.compaction_error()
        }
        #[pyo3(name = "ready_for_schema")]
        fn check_second(&self) -> bool {
            self.ready_for_schema()
        }
        fn checks<'py>(
            &self,
            py: Python<'py>,
            model: &str,
            metadata: &str,
        ) -> PyResult<Bound<'py, PyDict>> {
            let (models, network, recovery): (Vec<Value>, Value, Value) =
                serde_json::from_str(metadata)
                    .map_err(|_| PyValueError::new_err("invalid probe observations"))?;
            let checks = PyDict::new(py);
            for (name, ok) in CHECKS
                .into_iter()
                .zip(self.results(model, &models, &network, &recovery))
            {
                checks.set_item(name, if ok { "PASS" } else { "FAIL" })?;
            }
            Ok(checks)
        }
    }
    #[pyfunction]
    fn qualification_evidence<'py>(
        receipt: &Bound<'py, PyAny>,
        route: &str,
        version: &str,
        transport: &str,
        host: &Bound<'py, PyAny>,
        read: &Bound<'py, PyAny>,
    ) -> PyResult<(&'static str, Vec<Bound<'py, PyAny>>)> {
        Ok(
            match qualify(
                receipt,
                route,
                version,
                transport,
                || host.call0(),
                |map, key| map.cast::<PyDict>()?.get_item(key),
                |path, hash| read.call1((path, hash)),
            )? {
                Ok(rows) => ("", rows),
                Err(reason) => (reason, vec![]),
            },
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(qualification_evidence, m)?)?;
        m.add("QUALIFICATION_CHECKS", PyTuple::new(m.py(), CHECKS)?)?;
        m.add("MAX_PROBE_CALLS", MAX_CALLS)?;
        m.add_class::<Ledger>()
    }
}

#[test]
fn independent_replay_checks_order_and_restart_identity() {
    use serde_json::json;
    let mut proof = Proof {
        depth: Some(2),
        calls: [
            ("execute_action", "initial", 1),
            ("task_evidence", "initial", 1),
            ("task_evidence", "resumed", 1),
            ("execute_action", "resumed", 2),
            ("task_evidence", "resumed", 2),
        ]
        .map(|(name, phase, n)| (name.into(), phase.into(), n, 1))
        .into(),
    };
    let mut recovery = json!({"thread_id":"thread","resumed_thread_id":"thread",
        "first_process_id":21,"second_process_id":22,"compaction":{"thread_id":"thread","turn_id":"compact"}});
    let checks = |p: &Proof, r: &Value| {
        p.results(
            "m",
            &[json!({
                "completed":true,"stream_deltas":1,"single_attempt":true,"model":"m"
            })],
            &json!({"denied_before_connect":true}),
            r,
        )
    };
    assert_eq!(checks(&proof, &recovery), [true; 8]);
    proof.calls.swap(2, 3);
    assert!(!checks(&proof, &recovery)[7]);
    proof.calls.swap(2, 3);
    for pid in [json!(21), json!(false), json!(0), Value::Null] {
        recovery["second_process_id"] = pid;
        assert!(!checks(&proof, &recovery)[7]);
    }
}

#[test]
fn upgrade_requires_bound_observations_even_before_the_last_check() {
    use serde_json::json;
    let mut row = json!({"schema":"xcmax.runtime-qualification.v1", "model_kind":"real",
        "host_identity":"h", "route_identity":"r","runtime_transport":"t","codex_version":"v",
        "evidence_refs":["a"],"evidence_sha256":{"a":"hash"},"checks":{}});
    for key in &CHECKS[..CHECKS.len() - 1] {
        row["checks"][key] = "PASS".into();
    }
    let examine = |row: &Value, host: &str| {
        let mut observation = row.clone();
        observation["schema"] = "xcmax.runtime-qualification-evidence.v1".into();
        observation["ok"] = true.into();
        observation["host_identity"] = host.into();
        qualify(
            &row,
            "r",
            "v",
            "t",
            || Ok(&row["host_identity"]),
            |map, key| Ok(map.get(key.as_str().unwrap())),
            |path, hash| {
                assert_eq!((path, hash), (&json!("a"), &json!("hash")));
                Ok(&observation)
            },
        )
        .unwrap()
        .map(|items| items.len())
    };
    assert_eq!(
        examine(&row, "other"),
        Err("Runtime qualification evidence binding mismatch")
    );
    assert_eq!(examine(&row, "h"), Err("upgrade"));
    row["checks"][CHECKS.last().unwrap()] = "PASS".into();
    assert_eq!(examine(&row, "h"), Ok(1));
    row["evidence_refs"] = json!(["a", "a"]);
    assert_eq!(
        examine(&row, "h"),
        Err("Runtime qualification evidence digests are missing")
    );
}
