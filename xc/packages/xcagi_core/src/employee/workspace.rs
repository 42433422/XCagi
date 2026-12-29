//! Codex protocol/src/permissions.rs keeps * and ? inside a component.
//! Employee manifests treat brackets and braces literally, and a pattern
//! without separators applies to the basename at every depth.
#[cfg(feature = "python")]
use pyo3::prelude::*;

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_glob_pattern(pattern: &str) -> String {
    let mut chars = pattern.trim().chars().peekable();
    let mut out = String::from("^");
    while let Some(c) = chars.next() {
        match c {
            '*' if chars.next_if_eq(&'*').is_some() => {
                out.push_str(if chars.next_if_eq(&'/').is_some() {
                    "(?:.*/)?"
                } else {
                    ".*"
                });
            }
            '*' => out.push_str("[^/]*"),
            '?' => out.push_str("[^/]"),
            _ => out.push_str(&regex::escape(&c.to_string())),
        }
    }
    // Python re's $ also accepts a single trailing newline.
    out.push_str(r"\n?$");
    out
}

#[cfg_attr(feature = "python", pyclass(frozen))]
pub struct EmployeePathGlob {
    matcher: regex::Regex,
    basename: bool,
}

impl EmployeePathGlob {
    pub fn compile(pattern: &str) -> Result<Self, regex::Error> {
        Ok(Self {
            matcher: regex::Regex::new(&employee_glob_pattern(pattern))?,
            basename: !pattern.contains('/'),
        })
    }

    pub fn matches(&self, path: &str) -> bool {
        let target = if self.basename {
            path.rsplit_once('/').map_or(path, |(_, name)| name)
        } else {
            path
        };
        self.matcher.is_match(target)
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl EmployeePathGlob {
    #[new]
    fn new(pattern: &str) -> PyResult<Self> {
        Self::compile(pattern).map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))
    }

    #[pyo3(name = "matches")]
    fn py_matches(&self, path: &str) -> bool {
        self.matches(path)
    }
}

#[cfg(feature = "python")]
#[pyfunction]
pub(super) fn employee_workspace_paths<'py>(
    args: &Bound<'py, PyAny>,
) -> PyResult<Vec<(Bound<'py, PyAny>, bool)>> {
    use crate::context::View;
    let mut paths = vec![];
    let mut push = |v: Bound<'py, PyAny>, output| -> PyResult<()> {
        if v.is_string()
            && v.call_method0(pyo3::intern!(v.py(), "strip"))?
                .is_truthy()?
        {
            paths.push((v, output));
        }
        Ok(())
    };
    for (output, keys) in [
        (
            false,
            "file_path file_path_a file_path_b path filepath input_path src source",
        ),
        (
            true,
            "output_path out_path dest destination save_path output target",
        ),
    ] {
        for key in keys.split_ascii_whitespace() {
            if let Some(v) = args.get(key)? {
                push(v, output)?;
            }
        }
    }
    for key in ["file_paths", "paths", "files", "inputs", "targets"] {
        for v in args.field(key)?.list().into_iter().flatten() {
            push(v, false)?;
        }
    }
    Ok(paths)
}
