//! As in Codex models-manager, bundle the reviewed catalog with the kernel.
//! A name is never a grant. The host still checks entitlement before import.
use indexmap::{IndexMap, IndexSet};
#[cfg(feature = "python")]
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};
use std::{collections::HashMap, sync::LazyLock};

type Name = &'static str;
type Services = Vec<(Name, Vec<Name>)>;
type Aliases = Vec<(Name, Name, Name)>;
pub type Index<T> = IndexMap<Name, T>;

fn index<T>(kind: &str, entries: impl IntoIterator<Item = (Name, T)>) -> Result<Index<T>, String> {
    let mut exports = IndexMap::new();
    for (name, value) in entries {
        if exports.insert(name, value).is_some() {
            return Err(format!("duplicate {kind} export {name}"));
        }
    }
    Ok(exports)
}

fn names(groups: Services) -> impl Iterator<Item = (Name, Name)> {
    groups
        .into_iter()
        .flat_map(|(module, attrs)| attrs.into_iter().map(move |name| (name, module)))
}

pub fn service_index() -> Result<&'static Index<(Name, Name)>, Name> {
    static HOST: LazyLock<Result<Index<(Name, Name)>, String>> = LazyLock::new(|| {
        let (services, aliases): (Services, Aliases) =
            serde_json::from_str(include_str!("host_services.json")).map_err(|e| e.to_string())?;
        let direct = names(services).map(|(n, m)| (n, (m, n)));
        index(
            "host",
            direct.chain(aliases.into_iter().map(|(n, m, a)| (n, (m, a)))),
        )
    });
    HOST.as_ref().map_err(String::as_str)
}

pub fn package_index(package: &str) -> Result<&'static Index<Name>, Name> {
    type Packages = HashMap<Name, Result<Index<Name>, String>>;
    static PACKAGES: LazyLock<Result<Packages, String>> = LazyLock::new(|| {
        let catalogs: HashMap<Name, Services> =
            serde_json::from_str(include_str!("package_exports.json"))
                .map_err(|e| e.to_string())?;
        Ok(catalogs
            .into_iter()
            .map(|(p, groups)| (p, index("package", names(groups))))
            .collect())
    });
    PACKAGES
        .as_ref()
        .map_err(String::as_str)?
        .get(package)
        .ok_or("unknown package")?
        .as_ref()
        .map_err(String::as_str)
}

#[derive(serde::Serialize)]
pub struct Module {
    pub module_id: Name,
    pub display_name: Name,
    pub route: Name,
    pub source: Name,
    pub sync_scope: Name,
    pub active: bool,
    pub version: Name,
}

pub fn modules() -> impl Iterator<Item = Module> {
    [
        ("xcmax-admin", "服务器后台", "/xcmax-admin", "system"),
        ("chat", "智能对话", "/", "none"),
        ("ai-ecosystem", "智能生态", "/ai-ecosystem", "none"),
        ("model-payment", "模型服务", "/model-payment", "none"),
        ("products", "人员管理", "/products", "personnel,departments"),
        ("materials-list", "班次列表", "/materials-list", "materials"),
        ("materials", "排班资源", "/materials", "materials"),
        (
            "server-functions",
            "服务器功能模块",
            "/server-functions",
            "server,digest,all_hands",
        ),
        ("traditional-mode", "表格模式", "/traditional-mode", "none"),
        (
            "business-docking",
            "数据对接中心",
            "/business-docking",
            "none",
        ),
        ("orders", "考勤单管理", "/orders", "orders"),
        (
            "shipment-records",
            "考勤记录",
            "/shipment-records",
            "attendance",
        ),
        ("customers", "部门管理", "/customers", "departments"),
        ("data-sources", "客来来", "/kellai", "none"),
        ("print", "考勤表打印", "/print", "templates"),
        ("printer-list", "打印机列表", "/printer-list", "none"),
        (
            "template-preview",
            "模板库",
            "/template-preview",
            "templates",
        ),
        ("settings", "系统设置", "/settings", "system"),
        ("tools", "工具表", "/tools", "none"),
        ("approval-hub", "审批中心", "/approval-hub", "approvals"),
        ("other-tools", "员工工作流", "/other-tools", "none"),
    ]
    .into_iter()
    .map(|(module_id, display_name, route, sync_scope)| Module {
        module_id,
        display_name,
        route,
        sync_scope,
        source: "core",
        active: true,
        version: "1.0",
    })
}

fn clean(name: &str) -> &str {
    name.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
}
pub fn mod_ids<'a>(values: impl IntoIterator<Item = &'a str>) -> IndexSet<&'a str> {
    values
        .into_iter()
        .map(clean)
        .filter(|s| !s.is_empty())
        .collect()
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn host_services(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
    use pyo3::types::IntoPyDict;
    service_index()
        .map_err(PyValueError::new_err)?
        .iter()
        .map(|(&n, &v)| (n, v))
        .into_py_dict(py)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn package_exports<'py>(py: Python<'py>, package: &str) -> PyResult<Bound<'py, PyDict>> {
    use pyo3::types::IntoPyDict;
    package_index(package)
        .map_err(PyValueError::new_err)?
        .iter()
        .into_py_dict(py)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn core_modules(py: Python<'_>) -> PyResult<Vec<Bound<'_, PyDict>>> {
    modules()
        .map(|m| {
            let row = PyDict::new(py);
            row.set_item("module_id", m.module_id)?;
            row.set_item("display_name", m.display_name)?;
            row.set_item("route", m.route)?;
            row.set_item("source", m.source)?;
            row.set_item("sync_scope", m.sync_scope)?;
            row.set_item("active", m.active)?;
            row.set_item("version", m.version)?;
            Ok(row)
        })
        .collect()
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn ordered_mod_ids<'py>(values: &Bound<'py, PyAny>) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let unique = PyDict::new(values.py());
    for item in values.try_iter()? {
        let item = item?;
        if item.is_truthy()? {
            let raw = item.str()?;
            if raw.is_exact_instance_of::<pyo3::types::PyString>() {
                if let Ok(value) = raw.extract::<&str>() {
                    let key = clean(value);
                    if !key.is_empty() && key.len() == value.len() {
                        unique.set_item(&raw, ())?;
                    } else if !key.is_empty() {
                        unique.set_item(key, ())?;
                    }
                    continue;
                }
            }
            // Preserve custom __str__ implementations and non-UTF8 host text.
            let key = raw.call_method0("strip")?;
            if key.is_truthy()? {
                unique.set_item(key, ())?;
            }
        }
    }
    Ok(unique.iter().map(|(key, _)| key).collect())
}

#[test]
fn duplicates_cannot_replace_host_services() {
    assert!(index("host", [("read", "a"), ("read", "b")]).is_err());
    assert!(package_index("unregistered").is_err());
    assert_eq!(
        mod_ids([" x ", "y", "", "x"])
            .into_iter()
            .collect::<Vec<_>>(),
        ["x", "y"]
    );
}
