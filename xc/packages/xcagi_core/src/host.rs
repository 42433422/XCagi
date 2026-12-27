//! Embed the host catalog with the core as in Codex models-manager. Entries
//! describe available names only. Mod entitlement and lazy imports stay local.
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};

type Services = Vec<(&'static str, Vec<&'static str>)>;
type Aliases = Vec<(&'static str, &'static str, &'static str)>;

#[pyfunction]
pub fn host_services(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
    let (services, aliases): (Services, Aliases) =
        serde_json::from_str(include_str!("host_services.json"))
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
    let exports = PyDict::new(py);
    let names = services
        .into_iter()
        .flat_map(|(module, attrs)| attrs.into_iter().map(move |name| (name, module, name)));
    for (name, module, attr) in names.chain(aliases) {
        if exports.contains(name)? {
            return Err(PyValueError::new_err(format!(
                "duplicate host export {name}"
            )));
        }
        exports.set_item(name, (module, attr))?;
    }
    Ok(exports)
}

#[pyfunction]
pub fn core_modules(py: Python<'_>) -> PyResult<Vec<Bound<'_, PyDict>>> {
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
    .map(|(id, name, route, scope)| {
        let row = PyDict::new(py);
        row.set_item("module_id", id)?;
        row.set_item("display_name", name)?;
        row.set_item("route", route)?;
        row.set_item("source", "core")?;
        row.set_item("sync_scope", scope)?;
        row.set_item("active", true)?;
        row.set_item("version", "1.0")?;
        Ok(row)
    })
    .collect()
}

/// Expand ordered service groups into one public name index. The Python
/// package shares this order for star imports and resolves attributes lazily.
#[pyfunction]
pub fn package_exports<'py>(py: Python<'py>, package: &str) -> PyResult<Bound<'py, PyDict>> {
    let catalogs: std::collections::HashMap<&str, Services> =
        serde_json::from_str(include_str!("package_exports.json"))
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
    let exports = PyDict::new(py);
    for (module, names) in catalogs
        .get(package)
        .ok_or_else(|| PyValueError::new_err("unknown package"))?
    {
        for name in names {
            if exports.contains(name)? {
                return Err(PyValueError::new_err(format!(
                    "duplicate package export {name}"
                )));
            }
            exports.set_item(name, module)?;
        }
    }
    Ok(exports)
}

#[pyfunction]
pub fn ordered_mod_ids<'py>(values: &Bound<'py, PyAny>) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let unique = PyDict::new(values.py());
    for item in values.try_iter()? {
        let item = item?;
        if item.is_truthy()? {
            let key = item.str()?.call_method0("strip")?;
            if key.is_truthy()? {
                unique.set_item(key, ())?;
            }
        }
    }
    Ok(unique.iter().map(|(key, _)| key).collect())
}
