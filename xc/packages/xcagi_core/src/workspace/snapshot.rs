//! The host owns the file lock, handles and strict legacy JSON decoder.
//! One receipt rule governs both retention accounting and undo.
use crate::verification::Report;
#[cfg(feature = "python")]
use pyo3::prelude::*;

pub fn valid<R: Report>(row: &R, id: &str) -> Result<bool, R::Error> {
    let existed = row.field("existed")?;
    let pending = row.field("pending")?;
    let Some(after) = row.get("after_sha256")? else {
        return Ok(false);
    };
    if !row.text("snapshot_id", id)?
        || !row.nonempty(&["path"])?
        || !(pending.is_true() || pending.is_false())
        || !(existed.is_true() && row.digest("before_sha256")?
            || existed.is_false() && row.text("before_sha256", "")?)
        || !(after.is_null() || after.string().is_some_and(crate::digest_text))
    {
        return Ok(false);
    }
    let policy = row.field("mode_policy")?;
    if !policy.equals("posix_rwx")? {
        return Ok(policy.is_null() || policy.equals("content_only")?);
    }
    for (name, required) in [
        ("before_mode", existed.is_true()),
        ("after_mode", !after.is_null()),
    ] {
        let Some(mode) = row.get(name)? else {
            return Ok(false);
        };
        if required == mode.is_null() || (required && mode.bounded(0o777).is_none()) {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(feature = "python")]
#[pyfunction]
pub(super) fn snapshot_record_valid(row: &Bound<'_, PyAny>, id: &str) -> PyResult<bool> {
    valid(row, id)
}

// Codex git-utils/src/apply.rs uses the same Git options for --check and
// apply. A private XCAGI copy must also preserve mixed endings and mode.
#[cfg_attr(feature = "python", pyfunction)]
pub fn patch_changes_mode(diff: &str) -> bool {
    static MODE: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(r"(?m)^(?:old|new) mode[ \t]+[0-7]+[ \t]*\r?$").unwrap()
    });
    MODE.is_match(diff)
}

#[cfg_attr(feature = "python", pyfunction)]
pub fn patch_git_args(before: &[u8]) -> Vec<&'static str> {
    let mut endings = memchr::memchr_iter(b'\n', before).peekable();
    if endings.peek().is_some() && endings.all(|i| i > 0 && before[i - 1] == b'\r') {
        vec!["git"]
    } else {
        vec!["git", "-c", "core.autocrlf=false"]
    }
}

#[test]
fn a_permission_requires_corresponding_content() {
    use serde_json::json;
    let mut m = json!({"snapshot_id":"s","path":"a","existed":false,"pending":true,"before_sha256":"","after_sha256":null,"mode_policy":"posix_rwx","before_mode":null,"after_mode":null});
    assert!(valid(&&m, "s").unwrap());
    m["after_mode"] = json!(0o640);
    assert!(!valid(&&m, "s").unwrap());
    m["after_sha256"] = json!("a".repeat(64));
    assert!(valid(&&m, "s").unwrap());
    m["after_mode"] = json!(true);
    assert!(!valid(&&m, "s").unwrap());
}
