//! Adapt Codex state::try_claim_stage1_job to XCAGI's existing SQLite ledger.
//! Bind the intent and acquire ownership under a single immediate transaction.
//! Elapsed time alone never makes an unknown business effect safe to repeat.
use rusqlite::{
    params, Connection, OpenFlags, OptionalExtension, Result, Row, TransactionBehavior,
};
use std::{path::PathBuf, sync::Mutex, time::Duration};

pub type Claim = (Option<String>, Option<String>, bool, Option<String>);
pub type Owner<'a> = (&'a str, &'a str, &'a str);
const READ: &str =
    "SELECT fingerprint,owner,inflight,output_json FROM tool_idempotency WHERE scope_key=?";

fn claim(row: &Row<'_>) -> Result<Claim> {
    Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
}

fn classified(db: &Connection) -> Result<bool> {
    db.column_exists(None, "tool_idempotency", "effect_kind")
}

fn indexed(db: &Connection) -> Result<bool> {
    db.table_exists(None, "tool_idempotency_bindings")
}

// Server-only receipts predate the index. A new client key must not move them.
fn resolve(db: &Connection, key: &str, server: &str) -> Result<String> {
    if server.is_empty() {
        return Ok(key.into());
    }
    if indexed(db)? {
        if let Some(scope) = db
            .prepare_cached(
                "SELECT scope_key FROM tool_idempotency_bindings WHERE server_scope_key=?",
            )?
            .query_row([server], |r| r.get(0))
            .optional()?
        {
            return Ok(scope);
        }
    }
    legacy_or_new(db, key, server)
}

fn legacy_or_new(db: &Connection, key: &str, server: &str) -> Result<String> {
    Ok(if db
        .prepare_cached("SELECT 1 FROM tool_idempotency WHERE scope_key=?")?
        .exists([server])?
    {
        server
    } else {
        key
    }
    .into())
}

#[cfg_attr(feature = "python", pyo3::pyclass(frozen))]
pub struct ToolLedger(Backend);

enum Backend {
    File(PathBuf),
    Memory(Mutex<Connection>),
}

impl ToolLedger {
    pub fn file(path: PathBuf) -> Self {
        Self(Backend::File(path))
    }

    pub fn in_memory() -> Result<Self> {
        Ok(Self(Backend::Memory(Mutex::new(Self::open(
            std::path::Path::new(":memory:"),
            true,
        )?))))
    }

    // A private in-memory connection shares exactly the same schema, intent
    // binding and conditional writes as durable tools. Never call Python under its lock.
    fn with_db<T>(&self, write: bool, run: impl FnOnce(&mut Connection) -> Result<T>) -> Result<T> {
        match &self.0 {
            Backend::File(path) => run(&mut Self::open(path, write)?),
            Backend::Memory(db) => {
                let mut guard = db.lock().map_err(|_| rusqlite::Error::InvalidQuery)?;
                run(&mut guard)
            }
        }
    }

    fn open(path: &std::path::Path, write: bool) -> Result<Connection> {
        let mut flags = OpenFlags::SQLITE_OPEN_READ_ONLY;
        if write {
            flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE;
        }
        let mut db = Connection::open_with_flags(path, flags)?;
        db.busy_timeout(Duration::from_secs(5))?;
        if write && !(classified(&db)? && indexed(&db)?) {
            db.execute_batch("CREATE TABLE IF NOT EXISTS tool_idempotency(
                scope_key TEXT PRIMARY KEY, fingerprint TEXT, owner TEXT, inflight INTEGER, output_json TEXT, effect_kind TEXT);
                CREATE TABLE IF NOT EXISTS tool_idempotency_bindings(
                server_scope_key TEXT PRIMARY KEY, scope_key TEXT NOT NULL);")?;
            if !classified(&db)? {
                let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
                if !classified(&tx)? {
                    tx.execute(
                        "ALTER TABLE tool_idempotency ADD COLUMN effect_kind TEXT",
                        [],
                    )?;
                }
                tx.commit()?;
            }
        }
        Ok(db)
    }

    pub fn address(&self, key: &str, server: &str) -> Result<String> {
        self.with_db(false, |db| {
            let tx = db.transaction()?;
            resolve(&tx, key, server)
        })
    }

    pub fn acquire(
        &self,
        key: &str,
        server: &str,
        (digest, owner, kind): Owner<'_>,
    ) -> Result<(String, Option<Claim>)> {
        self.with_db(true, |db| {
            let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
            // Check the bound receipt under the same write fence before attempting
            // either insert. A released binding without a claim must still reacquire.
            let scope = if server.is_empty() {
                key.into()
            } else {
                let bound = tx.prepare_cached(
                    "SELECT fingerprint,owner,inflight,output_json,b.scope_key,t.scope_key IS NOT NULL
                     FROM tool_idempotency_bindings b LEFT JOIN tool_idempotency t USING(scope_key)
                     WHERE b.server_scope_key=?"
                )?.query_row([server], |row| {
                    let present = row.get::<_,bool>(5)?;
                    Ok((row.get::<_, String>(4)?, present.then(|| claim(row)).transpose()?))
                }).optional()?;
                match bound {
                    Some(existing @ (_, Some(_))) => {
                        tx.commit()?;
                        return Ok(existing);
                    }
                    Some((released, None)) => released,
                    None => {
                        let scope = legacy_or_new(&tx, key, server)?;
                        tx.prepare_cached("INSERT INTO tool_idempotency_bindings(server_scope_key,scope_key) VALUES(?,?)")?.execute(params![server, scope])?;
                        scope
                    }
                }
            };
            let changed = tx.prepare_cached(
                "INSERT INTO tool_idempotency(scope_key,fingerprint,owner,inflight,output_json,effect_kind)
                VALUES(?,?,?,1,'',?) ON CONFLICT(scope_key) DO NOTHING",
            )?.execute(params![scope, digest, owner, kind])?;
            let existing = if changed == 1 {
                None
            } else {
                Some(tx.prepare_cached(READ)?.query_row( [&scope], claim)?)
            };
            tx.commit()?;
            Ok((scope, existing))
        })
    }

    pub fn finish(
        &self,
        key: &str,
        owner: &str,
        output: Option<&str>,
        replacement: Option<Owner<'_>>,
    ) -> Result<bool> {
        self.with_db(true, |db| {
            // The single conditional statement is the entire ownership transfer.
            // A historical or inconsistent effect classification stays unknown.
            let n = match (replacement, output) {
                (Some((digest, next, kind)), _) => db.execute(
                    "UPDATE tool_idempotency SET fingerprint=?,owner=?,output_json='',
                effect_kind=CASE WHEN effect_kind=? THEN effect_kind ELSE 'unknown' END
                WHERE scope_key=? AND owner=? AND inflight=1",
                    params![digest, next, kind, key, owner],
                )?,
                (_, Some(receipt)) => db.execute(
                    "UPDATE tool_idempotency SET inflight=0,output_json=?
                WHERE scope_key=? AND owner=? AND inflight=1",
                    params![receipt, key, owner],
                )?,
                _ => db.execute(
                    "DELETE FROM tool_idempotency WHERE scope_key=? AND owner=? AND inflight=1",
                    [key, owner],
                )?,
            };
            Ok(n == 1)
        })
    }

    pub fn lookup(&self, key: &str, readonly: bool) -> Result<Option<Claim>> {
        self.with_db(!readonly, |db| {
            db.prepare_cached(READ)?.query_row([key], claim).optional()
        })
    }

    pub fn matched(&self, prefix: &str, suffix: &str) -> Result<Vec<(Claim, Option<String>)>> {
        self.with_db(false, |db| {
            let tx = db.transaction()?;
            let kind = if classified(&tx)? {
                "effect_kind"
            } else {
                "NULL"
            };
            // Binary comparisons keep LIKE wildcards, case and embedded NULs literal.
            // Only matching tenant rows cross the database boundary.
            let linked = if indexed(&tx)? {
                "OR scope_key IN (SELECT scope_key FROM tool_idempotency_bindings
                WHERE instr(CAST(server_scope_key AS BLOB),?1)=1 AND substr(CAST(server_scope_key AS BLOB),-length(?2))=?2)"
            } else {
                ""
            };
            let sql = format!("SELECT fingerprint,owner,inflight,output_json,{kind} FROM tool_idempotency
                WHERE instr(CAST(scope_key AS BLOB),?1)=1 AND (substr(CAST(scope_key AS BLOB),-length(?2))=?2 {linked})");
            let mut stmt = tx.prepare(&sql)?;
            let rows = stmt.query_map([prefix.as_bytes(), suffix.as_bytes()], |r| {
                Ok((claim(r)?, r.get(4)?))
            })?;
            rows.collect()
        })
    }
}

#[cfg(feature = "python")]
mod python {
    use super::*;
    use pyo3::prelude::*;
    pyo3::import_exception!(sqlite3, OperationalError);

    fn error(e: rusqlite::Error) -> PyErr {
        OperationalError::new_err(e.to_string())
    }

    #[pymethods]
    impl ToolLedger {
        #[new]
        fn new(path: PathBuf) -> Self {
            Self::file(path)
        }
        #[staticmethod]
        fn memory() -> PyResult<Self> {
            Self::in_memory().map_err(error)
        }
        fn scope(&self, py: Python<'_>, key: &str, server: &str) -> PyResult<String> {
            py.detach(|| self.address(key, server)).map_err(error)
        }
        fn claim(
            &self,
            py: Python<'_>,
            key: &str,
            server: &str,
            identity: Owner<'_>,
        ) -> PyResult<(String, Option<Claim>)> {
            py.detach(|| self.acquire(key, server, identity))
                .map_err(error)
        }
        fn update(
            &self,
            py: Python<'_>,
            key: &str,
            owner: &str,
            output: Option<&str>,
            replacement: Option<Owner<'_>>,
        ) -> PyResult<bool> {
            py.detach(|| self.finish(key, owner, output, replacement))
                .map_err(error)
        }
        fn read(&self, py: Python<'_>, key: &str, readonly: bool) -> PyResult<Option<Claim>> {
            py.detach(|| self.lookup(key, readonly)).map_err(error)
        }
        fn effects(
            &self,
            py: Python<'_>,
            prefix: &str,
            suffix: &str,
        ) -> PyResult<Vec<(Claim, Option<String>)>> {
            py.detach(|| self.matched(prefix, suffix)).map_err(error)
        }
        fn scan(&self, py: Python<'_>, visit: &Bound<'_, PyAny>) -> PyResult<()> {
            const SCAN: &str =
                "SELECT fingerprint,owner,inflight,output_json FROM tool_idempotency";
            if let Backend::File(path) = &self.0 {
                let db = py.detach(|| Self::open(path, true)).map_err(error)?;
                let mut query = db.prepare(SCAN).map_err(error)?;
                for row in query.query_map([], claim).map_err(error)? {
                    visit.call1((row.map_err(error)?,))?;
                }
            } else {
                let rows = py
                    .detach(|| {
                        self.with_db(false, |db| {
                            let mut query = db.prepare(SCAN)?;
                            let rows = query.query_map([], claim)?;
                            rows.collect::<Result<Vec<_>>>()
                        })
                    })
                    .map_err(error)?;
                for row in rows {
                    visit.call1((row,))?;
                }
            }
            Ok(())
        }
        fn clear_for_tests(&self, py: Python<'_>) -> PyResult<()> {
            py.detach(|| {
                self.with_db(true, |db| {
                    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
                    tx.execute_batch(
                        "DELETE FROM tool_idempotency_bindings; DELETE FROM tool_idempotency;",
                    )?;
                    tx.commit()
                })
            })
            .map_err(error)
        }
    }
}

#[test]
fn an_unindexed_claim_keeps_its_original_address() {
    let mut db = Connection::open_in_memory().unwrap();
    db.execute_batch("CREATE TABLE tool_idempotency(scope_key TEXT PRIMARY KEY); INSERT INTO tool_idempotency VALUES('legacy')").unwrap();
    assert_eq!(resolve(&db, "new", "legacy").unwrap(), "legacy");
    let tx = db.transaction().unwrap();
    assert!(!classified(&tx).unwrap());
    assert!(!indexed(&tx).unwrap());
}
