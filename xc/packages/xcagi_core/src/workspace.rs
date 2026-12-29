//! Bound workspace tools. Only the pinned sandbox and standalone patch helper
//! run outside XCAGI. No app-server, inherited provider environment or retry.
use serde_json::{json, Value};
use std::path::{Component, Path};

#[cfg(unix)]
pub mod process;
pub mod snapshot;

// Validate raw segments before Path normalizes empty and dot components.
// Only development evidence permits nested paths and reserves Git metadata.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn workspace_name_valid(name: &[u8], development: bool) -> bool {
    let blocked = if development { b"\\:\0" } else { b"\\/\0" };
    !name.iter().any(|b| blocked.contains(b))
        && name
            .split(|&b| b == b'/')
            .all(|part| !matches!(part, b"" | b"." | b"..") && (!development || part != b".git"))
}

pub fn tools() -> Vec<Value> {
    [("exec_command","Run a non-login /bin/sh command inside the private task directory. Use a standalone apply_patch heredoc to edit files. Set tty for interactive input.",
      json!({"cmd":{"type":"string"},"workdir":{"type":"string","description":"Relative directory within the task"},"tty":{"type":"boolean"},"login":{"const":false,"type":"boolean"}}),vec!["cmd"]),
     ("write_stdin","Send text to a running terminal session, or poll with empty chars.",
      json!({"session_id":{"type":"integer"},"chars":{"type":"string"}}),vec!["session_id","chars"])]
        .into_iter().map(|(name,description,mut properties,required)|{
            properties["yield_time_ms"]=json!({"type":"integer","minimum":0,"maximum":30000});
            properties["max_output_tokens"]=json!({"type":"integer","minimum":1,"maximum":4096});
            json!({"type":"function","name":name,"description":description,"strict":false,
                "parameters":{"type":"object","properties":properties,"required":required,"additionalProperties":false}})
        }).collect()
}

const MAX_STDIN: usize = 8000;
const INVALID: &str = "xiaox_workspace_invalid";
pub fn validate(name: &str, args: &Value) -> Result<(), &'static str> {
    let fields = args.as_object().ok_or(INVALID)?;
    let exec = name == "exec_command";
    let valid = fields.iter().all(|(key, v)| match key.as_str() {
        "yield_time_ms" => v.as_u64().is_some_and(|n| n <= 30000),
        "max_output_tokens" => v.as_u64().is_some_and(|n| (1..=4096).contains(&n)),
        "cmd" if exec => v
            .as_str()
            .is_some_and(|s| !s.trim().is_empty() && s.len() <= 65536 && !s.contains('\0')),
        "workdir" if exec => v.as_str().is_some_and(|s| {
            !s.is_empty()
                && s.len() <= 4096
                && !s.contains('\0')
                && Path::new(s)
                    .components()
                    .all(|c| matches!(c, Component::Normal(_) | Component::CurDir))
        }),
        "login" if exec => v == false,
        "tty" if exec => v.is_boolean(),
        "session_id" if !exec => v.as_u64().is_some_and(|id| id > 0),
        "chars" if !exec => v.as_str().is_some_and(|s| s.len() <= MAX_STDIN),
        _ => false,
    });
    let required = match name {
        "exec_command" => fields.contains_key("cmd"),
        "write_stdin" => fields.contains_key("session_id") && fields.contains_key("chars"),
        _ => false,
    };
    (valid && required).then_some(()).ok_or(INVALID)
}

// Only a single, complete heredoc denotes a patch. The patch body is data,
// never shell-expanded, and Codex's own parser determines success.
pub fn patch(args: &Value) -> Option<&str> {
    let (head, body) = args["cmd"].as_str()?.trim().split_once('\n')?;
    let marker = head
        .strip_prefix("apply_patch")?
        .trim()
        .strip_prefix("<<")?
        .trim();
    let marker = marker
        .strip_prefix('\'')
        .and_then(|s| s.strip_suffix('\''))
        .or_else(|| marker.strip_prefix('"').and_then(|s| s.strip_suffix('"')))
        .unwrap_or(marker);
    let (body, tail) = body.rsplit_once('\n')?;
    (tail == marker
        && !marker.is_empty()
        && marker
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_')
        && body.starts_with("*** Begin Patch\n")
        && body.ends_with("\n*** End Patch")
        && !body.lines().any(|s| s == marker))
    .then_some(body)
}

#[cfg(unix)]
pub mod host {
    use super::*;
    #[cfg(feature = "python")]
    use pyo3::{exceptions::PyValueError, prelude::*};
    use std::{io, path::PathBuf, process::Command};

    #[cfg_attr(feature = "python", pyclass(frozen, module = "xcagi_core"))]
    pub struct WorkspaceSession {
        binary: PathBuf,
        home: PathBuf,
        scope: String,
        sessions: process::Sessions,
    }
    impl WorkspaceSession {
        fn run(&self, name: &str, args: &Value, timeout: u64) -> io::Result<Value> {
            let root = self.home.join("workspace");
            let dir = args["workdir"].as_str().unwrap_or(".");
            let wait = args["yield_time_ms"]
                .as_u64()
                .unwrap_or(if name == "exec_command" { 10000 } else { 1000 });
            let mut result = if name == "exec_command" {
                if root.canonicalize()? != root
                    || !root.join(dir).canonicalize()?.starts_with(&root)
                    || self
                        .home
                        .join("config.toml")
                        .symlink_metadata()?
                        .is_symlink()
                {
                    return Err(io::ErrorKind::PermissionDenied.into());
                }
                let mut command = Command::new(&self.binary);
                command
                    .current_dir(&root)
                    .env_clear()
                    .env("HOME", &self.home)
                    .env("CODEX_HOME", &self.home)
                    .env("TMPDIR", self.home.join("tmp"))
                    .env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
                    .args([
                        "sandbox",
                        "-P",
                        crate::wire::WORKSPACE,
                        "--",
                        "/bin/sh",
                        "-c",
                        "cd -P \"$1\" || exit 1; shift; exec \"$@\"",
                        "xcagi",
                    ])
                    .arg(format!("./{dir}"));
                if let Some(data) = patch(args) {
                    command
                        .arg(&self.binary)
                        .arg("--codex-run-as-apply-patch")
                        .arg(data);
                    // A fileChange can only complete on exit. Never turn a pending
                    // process into a successful edit, even with yield_time_ms=0.
                    let result =
                        self.sessions
                            .exec_command(command, false, 30000, timeout.min(29000))?;
                    if let Some(id) = result.session_id {
                        self.sessions.cancel(id);
                        return Err(io::ErrorKind::TimedOut.into());
                    }
                    result
                } else {
                    command.args(["/bin/sh", "-c", args["cmd"].as_str().unwrap()]);
                    self.sessions
                        .exec_command(command, args["tty"] == true, wait, timeout)?
                }
            } else {
                self.sessions.write_stdin(
                    args["session_id"].as_u64().unwrap(),
                    args["chars"].as_str().unwrap(),
                    wait,
                )?
            };
            let budget = args["max_output_tokens"].as_u64().unwrap_or(4096) as usize * 4;
            if result.output.len() > budget {
                result
                    .output
                    .truncate(result.output.floor_char_boundary(budget));
                result.truncated = true;
            }
            let failed = result.timed_out
                || result.cancelled
                || result.exit_code.is_some_and(|code| code != 0);
            let summary = if result.timed_out {
                "Process timed out".to_owned()
            } else if result.cancelled {
                "Process cancelled".to_owned()
            } else if let Some(id) = result.session_id {
                format!("Process running with session ID {id}")
            } else if let Some(code) = result.exit_code {
                format!("Process exited with code {code}")
            } else {
                return Err(io::ErrorKind::UnexpectedEof.into());
            };
            let suffix = if result.truncated {
                "\n[output truncated]"
            } else {
                ""
            };
            Ok(
                json!({"status":if failed{"failed"}else{"completed"},"cwd":dir,"exitCode":result.exit_code,
                "processId":result.session_id.map(|id|id.to_string()),
                "output":format!("{summary}\nOutput:\n{}{suffix}",result.output)}),
            )
        }

        pub fn open(binary: PathBuf, home: PathBuf, scope: String) -> io::Result<Self> {
            let home = home.canonicalize()?;
            if !binary.is_absolute() || !binary.is_file() || binary.starts_with(&home) {
                return Err(io::ErrorKind::InvalidInput.into());
            }
            Ok(Self {
                binary,
                home,
                scope,
                sessions: Default::default(),
            })
        }
        pub fn dispatch(
            &self,
            turn: &mut crate::agent_turn::sampling::Sampling,
            timeout: u64,
        ) -> io::Result<()> {
            turn.execute_workspace(&self.scope, |name, args| self.run(name, args, timeout))
        }
    }
    #[cfg(feature = "python")]
    #[pymethods]
    impl WorkspaceSession {
        #[new]
        fn new(binary: PathBuf, home: PathBuf, scope: String) -> PyResult<Self> {
            Self::open(binary, home, scope).map_err(|_| PyValueError::new_err(INVALID))
        }
        fn execute(
            &self,
            py: Python<'_>,
            turn: &mut crate::agent_turn::sampling::Sampling,
            timeout: u64,
        ) -> PyResult<()> {
            Ok(py.detach(|| self.dispatch(turn, timeout))?)
        }
        fn close(&self, py: Python<'_>) {
            py.detach(|| self.sessions.cancel_all());
        }
    }
}

#[cfg(feature = "python")]
pub fn register(_m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    use pyo3::{types::PyModuleMethods, wrap_pyfunction};
    _m.add_function(wrap_pyfunction!(workspace_name_valid, _m)?)?;
    _m.add_function(wrap_pyfunction!(snapshot::snapshot_record_valid, _m)?)?;
    _m.add_function(wrap_pyfunction!(snapshot::patch_git_args, _m)?)?;
    _m.add_function(wrap_pyfunction!(snapshot::patch_changes_mode, _m)?)?;
    #[cfg(unix)]
    {
        _m.add_class::<host::WorkspaceSession>()?;
    }
    Ok(())
}

#[test]
fn evidence_and_ledger_names_have_distinct_scopes() {
    assert!(workspace_name_valid(b"src/app.py", true));
    assert!(!workspace_name_valid(b"src/app.py", false));
    for path in [
        "", "/x", "a//b", "a/./b", "..", "a\\b", "x\0", ".git/x", "C:x",
    ] {
        assert!(!workspace_name_valid(path.as_bytes(), true));
    }
}

#[test]
fn private_tools_reject_overrides_and_mixed_patches() {
    for bad in [
        json!({"cmd":"pwd","workdir":"../a"}),
        json!({"cmd":"pwd","workdir":"/"}),
        json!({"cmd":"pwd","login":true}),
        json!({"cmd":"pwd","env":{}}),
        json!({"cmd":"pwd","sandbox_permissions":"require_escalated"}),
    ] {
        assert!(validate("exec_command", &bad).is_err());
    }
    let cmd="apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: report\n+hello\n*** End Patch\nPATCH";
    assert!(patch(&json!({"cmd":cmd})).is_some());
    assert!(patch(&json!({"cmd":format!("{cmd}\npwd")})).is_none());
}
