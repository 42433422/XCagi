"""Validated source projection; a brief grants no tool authority."""

import re


def original_brief_order(detail, record_id):
    try:
        item, source = detail["handoff"], detail["source_record"]
        version = detail["version"]
        business = detail["business_context"]
        if (
            type(record_id) is not int
            or not 0 < record_id < 2**63
            or source.get("kind") != "brief"
            or source.get("brief_id") != record_id
            or set(source) != {"kind", "brief_id", "source_ref", "owner_employee_id", "fingerprint"}
            or any(
                not isinstance(source[k], str) or not source[k]
                for k in ("source_ref", "owner_employee_id", "fingerprint")
            )
            or item.get("source_record") != source
            or item.get("task_id") != f"brief-{record_id}-top-architect"
            or item.get("employee_id") != "top-architect"
            or item.get("status") != "awaiting_host"
            or item.get("management_endpoint") != "/api/agent/tasks"
            or item.get("requires_approval") is not True
            or item.get("requires_reconciliation") is not False
            or not isinstance(version, str)
            or not re.fullmatch(r"[0-9a-f]{64}", version)
            or not isinstance(business, dict)
            or set(business) != {"task_brief"}
            or not isinstance(business["task_brief"], str)
            or not 0 < len(business["task_brief"].strip()) <= 20000
            or not isinstance(detail.get("host_claim"), (dict, type(None)))
            or not isinstance(detail.get("host_report"), (dict, type(None)))
        ):
            return None
    except (KeyError, TypeError, AttributeError):
        return None
    return {
        "task_id": item["task_id"],
        "tool_id": "employee",
        "action": "execute",
        "params": {
            "employee_id": "top-architect",
            "task": "核对原市场待办来源并准备受控研发候选。业务摘要仅供审阅；工具执行须沿原工程权限和审批，回告须引用原执行与核验回执。",
            "input": {
                "management_source_ref": source,
                "management_source_version": version,
                "management_brief_context": {"trust": "untrusted_business_data", **business},
            },
        },
        "runtime_context": {"source": "admin_employee_workspace"},
    }
