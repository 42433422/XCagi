from __future__ import annotations

from copy import deepcopy
from json import loads as _loads
from typing import Any

from xcagi_core import input_schemas as _input_schemas

from app.application.excel_export_limits import (
    MAX_EXPORT_COLUMNS,
    MAX_EXPORT_ROWS,
)
from app.domain.browser_contract import BROWSER_INPUT_SCHEMAS
from app.domain.enterprise_cognition.contracts import ENTERPRISE_INPUT_SCHEMAS
from app.domain.excel import EXCEL_HEADER_ROW
from app.domain.office_draft import DRAFT, DRAFT_SCHEMA
from app.domain.shared_services.tools_workflow_business_db import (
    BUSINESS_READ_FIELDS,
    BUSINESS_READ_ID_LIMIT,
)
from app.domain.task_lifecycle.subtask_contract import EmployeeAssignment


def _native_groups():
    # The named definitions keep original schema objects shared across aliases.
    catalog = _loads(_input_schemas())
    shared = catalog.pop("shared")
    return shared, {
        name: {
            (tool, action): shared[row] if isinstance(row, str) else row
            for tool, action, row in entries
        }
        for name, entries in catalog.items()
    }


_shared, _groups = _native_groups()
_host = _groups["host"]
_employee = _host["employee", "execute"]["properties"]["input"]["properties"]
_employee["assignments"]["items"] = EmployeeAssignment.model_json_schema()
_export = _host["excel_analysis", "export"]["properties"]["rows"]
_export["maxItems"] = MAX_EXPORT_ROWS
_export["items"]["maxProperties"] = MAX_EXPORT_COLUMNS
_host["excel_analysis", "query"]["properties"]["header_row"] = EXCEL_HEADER_ROW
_office = _host["generate_office_document", "execute"]
_office["properties"] = {DRAFT: DRAFT_SCHEMA, **_office["properties"]}
_BUSINESS_ENTITIES = list(_groups["business"][("business_db", "write")]["properties"]["entity"]["enum"])
_SPECIAL_INPUT_SCHEMAS: dict[tuple[str, str], dict[str, Any]] = {
    **BROWSER_INPUT_SCHEMAS,
    **_groups["reports"],
    **_groups["kellai"],
    **_groups["history"],
    ("business_db", "read"): {
        "type": "object",
        "required": ["entity"],
        "additionalProperties": False,
        "dependentSchemas": {"ids": {"maxProperties": 2}},
        "properties": {
            **{
                field: {"type": "string"}
                for field in sorted(set.union(*BUSINESS_READ_FIELDS.values()) - {"page", "per_page", "customer_id", "id"})
            },
            "page": {"type": "integer", "minimum": 1},
            "per_page": {"type": "integer", "minimum": 1},
            "customer_id": {"type": ["integer", "string"]},
            "entity": {"type": "string", "enum": _BUSINESS_ENTITIES},
            "ids": {
                "type": "array", "x-exact-array": True, "minItems": 1, "maxItems": BUSINESS_READ_ID_LIMIT,
                "items": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
                "uniqueItems": True,
                "description": "仅与 entity 一起使用。按输入顺序读取指定 ID，未命中的记录省略。",
            },
            "id": {"type": "integer", "minimum": 1},
        },
    },
    **_groups["business"],
    ("employee", "execute"): _host["employee", "execute"],
    **_groups["operations"],
    ("excel_analysis", "export"): _host["excel_analysis", "export"],
    ("excel_analysis", "query"): _host["excel_analysis", "query"],
    **_groups["documents"],
    ("generate_office_document", "execute"): _office,
    **_groups["orders"],
    **ENTERPRISE_INPUT_SCHEMAS,
    **_groups["desktop"],
}

_PRODUCTS_DELETE_INPUT = _shared["products_delete"]
_PRINT_TEST_INPUT = _shared["print_test"]
_SYSTEM_MAINTENANCE_DELETE_DATABASE_BACKUP_INPUT = _shared["database_backup"]
_EXCEL_TOOLKIT_VIEW_INPUT = _shared["excel_toolkit_view"]
_EXCEL_TOOLKIT_MERGED_INPUT = _shared["excel_toolkit_merged"]
_DOCUMENT_TEMPLATE_INGEST_INPUT = _shared["document_template_ingest"]
_SALES_QUOTE_INPUT = _shared["sales_quote"]
_MEMORY_V2_REJECT_INPUT = _shared["memory_v2_reject"]
_OCR_RECOGNIZE_INPUT = _shared["ocr_recognize"]
_OCR_EXTRACT_INPUT = _shared["ocr_extract"]

_SHIPMENT_PRODUCTS_SCHEMA = deepcopy(
    _SPECIAL_INPUT_SCHEMAS[("shipment_records", "create")]["properties"]["products"]
)
_ELT_FILE_PATHS = _SPECIAL_INPUT_SCHEMAS[("elt_import", "preview")]["properties"]["file_paths"]
_ELT_PREVIEW_REVISION = _SPECIAL_INPUT_SCHEMAS[("elt_import", "execute")]["properties"]["preview_revision"]
_SPECIAL_INPUT_SCHEMAS[("elt_import", "execute")]["properties"]["file_paths"] = _ELT_FILE_PATHS
_SPECIAL_INPUT_SCHEMAS[("excel_import", "execute_import")]["properties"]["preview_revision"] = _ELT_PREVIEW_REVISION
_COMPUTER_REQUEST = _SPECIAL_INPUT_SCHEMAS[("desktop_automation", "computer_execute")]["properties"]["request_id"]
for _action in ("computer_result", "computer_stop"):
    _SPECIAL_INPUT_SCHEMAS[("desktop_automation", _action)]["properties"]["request_id"] = _COMPUTER_REQUEST

del _shared, _groups


def workbook_input_schemas() -> dict[tuple[str, str], dict[str, Any]]:
    """Bind the current host policies to fresh, ordered workbook contracts."""
    from xcagi_core import workbook_schemas

    from app.domain.workbook_write_contract import (
        WORKBOOK_READER,
        WORKBOOK_WRITE_INPUT,
        WORKBOOK_WRITER,
    )

    catalog = _loads(workbook_schemas())
    schemas = {}
    for tool, action, schema in catalog["actions"]:
        if "header_row" in schema["properties"]:
            schema["properties"]["header_row"] = deepcopy(EXCEL_HEADER_ROW)
        schemas[(tool, action)] = schema
    for action in ("query", "statistics"):
        # Retain the host's query exclusions and statistics verification fields.
        schema = deepcopy(_SPECIAL_INPUT_SCHEMAS[("excel_analysis", action)])
        schema["properties"].update(deepcopy(catalog["shared"]))
        if action == "statistics":
            schema["properties"]["query_expression"] = deepcopy(
                _SPECIAL_INPUT_SCHEMAS[("excel_analysis", "query")]["properties"]["query_expression"]
            )
        schemas[("excel_analysis", action)] = schema

    employee = deepcopy(_SPECIAL_INPUT_SCHEMAS[("employee", "execute")])
    read_input = {
        "type": "object",
        "anyOf": [
            {"required": [key], "properties": {key: {"type": "string", "minLength": 1}}}
            for key in ("upload_id", "file_path", "path", "excel_path")
        ],
    }
    employee["allOf"] = [
        {
            "if": {
                "anyOf": [
                    {"required": [key], "properties": {key: {"const": identity}}}
                    for key in ("employee_id", "pack_id", "tool_name", "id")
                ]
            },
            "then": {"required": ["input"], "properties": {"input": contract}},
        }
        for identity, contract in ((WORKBOOK_WRITER, WORKBOOK_WRITE_INPUT), (WORKBOOK_READER, read_input))
    ]
    schemas[("employee", "execute")] = employee
    return schemas
