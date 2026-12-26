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
from app.domain.shared_services.kellai_tool_contract import KELLAI_INPUT_SCHEMAS
from app.domain.shared_services.tools_workflow_business_db import (
    BUSINESS_READ_FIELDS,
    BUSINESS_READ_ID_LIMIT,
)
from app.domain.task_lifecycle.subtask_contract import EmployeeAssignment

from .report_input_schemas import REPORT_INPUT_SCHEMAS


def _object_schema(required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "required": required, "properties": properties}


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
_BUSINESS_ENTITIES = list(_groups["business"][("business_db", "write")]["properties"]["entity"]["enum"])
_SPECIAL_INPUT_SCHEMAS: dict[tuple[str, str], dict[str, Any]] = {
    **BROWSER_INPUT_SCHEMAS,
    **REPORT_INPUT_SCHEMAS,
    **KELLAI_INPUT_SCHEMAS,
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
    ("employee", "execute"): _object_schema(
        ["task"],
        {
            "employee_id": {
                "type": "string",
                "description": "员工包ID（如 xc-smart-accountant，可通过 capability_search 或 employee.list 查询）；也可填已安装员工包的精确名称（如 XC智能会计）",
            },
            "pack_id": {"type": "string"},
            "task": {"type": "string"},
            "input": {
                "type": "object",
                "properties": {
                    "user_request": {"type": "string"},
                    "assignments": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 256,
                        "items": EmployeeAssignment.model_json_schema(),
                        "description": "将任务自主拆分为独立任务提案；task_id 仅是本次提案内的局部标识，depends_on 和 {{task_id.field}} 引用前置任务。同一员工可承担多个任务，所有任务仍须通过原权限、审批与独立验收。",
                    },
                    "table_json": {
                        "type": "object",
                        "properties": {
                            "columns": {"type": "array", "items": {"type": "string"}},
                            "rows": {"type": "array", "items": {"type": "object"}},
                        },
                    },
                },
            },
        },
    ),
    **_groups["operations"],
    ("excel_analysis", "export"): _object_schema(
        ["file_path", "rows"],
        {
            "file_path": {
                "type": "string",
                "pattern": r"[\s\S]*[^/\\]\.(?:[cC][sS][vV]|[xX][lL][sS][xX])$",
            },
            "rows": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_EXPORT_ROWS,
                "items": {"type": "object", "maxProperties": MAX_EXPORT_COLUMNS},
            },
        },
    ),
    ("excel_analysis", "query"): {
        **_object_schema(
            ["file_path"],
            {
                "file_path": {"type": "string"},
                "query_expression": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2048,
                    "pattern": r"[\s\S]*\S[\s\S]*",
                    "description": "根据用户问题与实际列名生成筛选表达式，如 count > 1 and item in ['paint']；仅支持列名、字面量、比较、布尔与算术运算，不接受函数调用或 Python 代码。",
                },
                "question": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "pattern": r"[\s\S]*\S[\s\S]*",
                    "description": "按真实列样本生成有界只读JSON查询计划；与query_expression互斥，不接受Python代码",
                },
                "sheet_name": {"type": "string"},
                "header_row": EXCEL_HEADER_ROW,
                "offset": {"type": "integer"},
                "max_rows": {"type": "integer"},
            },
        ),
        "oneOf": [
            {"required": ["question"]},
            {"required": ["query_expression"]},
        ],
    },
    **_groups["documents"],
    ("generate_office_document", "execute"): _object_schema(
        [],
        {
            DRAFT: DRAFT_SCHEMA,
            "user_request": {
                "type": "string",
                "description": "无模板自由生成时的业务需求描述；传 rows/values 或模板参数时不强制",
            },
            "prompt": {"type": "string", "description": "同 user_request"},
            "request": {"type": "string", "description": "同 user_request"},
            "output_format": {
                "type": "string",
                "enum": ["docx", "xlsx"],
                "description": "输出格式；不传时按模板类型决定（Word 模板 docx，Excel 模板 xlsx），非模板 rows 默认 xlsx",
            },
            "template_id": {
                "type": "string",
                "description": "模板库模板 ID（先用 document_template.list 查询；按模板套打生产单/对账单必传）",
            },
            "template_name": {
                "type": "string",
                "description": "模板名称（如 客户欠款对账单模板、26年生产单模板）",
            },
            "template": {
                "type": "string",
                "description": "模板名称或 ID（template_id/template_name 的别名）",
            },
            "file_path": {"type": "string"},
            "source_file": {"type": "string"},
            "sheet_name": {"type": "string", "description": "Excel 模板工作表名（可选）"},
            "rows": {
                "type": "array",
                "items": {"type": "object"},
                "description": "明细行 {列名: 值} 列表；模板套打对应 Excel 明细表，非模板生成真实表格",
            },
            "values": {
                "type": "object",
                "additionalProperties": True,
                "description": "模板字段名到值的映射（套打填充字段）；非模板时生成键值汇总表",
            },
            "replacements": {"type": "object", "additionalProperties": True, "description": "模板占位符替换映射"},
            "field_mapping": {"type": "object", "additionalProperties": True, "description": "业务字段到模板列名的映射"},
            "output_name": {"type": "string", "description": "输出文件名（可含 .xlsx/.docx 后缀）"},
        },
    ),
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


def _workbook_input_schema(name: str, required: list[str]) -> dict[str, Any]:
    from app.application.tools.workflow_tools.catalog_excel import excel_tool_specs

    function = next(
        tool["function"] for tool in excel_tool_specs() if tool["function"]["name"] == name
    )
    schema: dict[str, Any] = deepcopy(function["parameters"])
    schema["properties"].pop("action", None)
    schema["required"] = required
    return schema


def workbook_input_schemas() -> dict[tuple[str, str], dict[str, Any]]:
    """Reuse the public catalog after ToolSpec initialization, without eager tool imports."""
    from app.domain.workbook_write_contract import (
        WORKBOOK_READER,
        WORKBOOK_WRITE_INPUT,
        WORKBOOK_WRITER,
    )

    schemas = {
        ("excel_analysis", "read"): _workbook_input_schema("excel_analysis", []),
        ("excel_analysis", "structure"): _workbook_input_schema("excel_analysis", ["file_path"]),
        ("excel_analysis", "aggregate"): _workbook_input_schema(
            "excel_analysis", ["file_path", "metrics"]
        ),
        ("excel_join_compare", "join"): _workbook_input_schema(
            "excel_join_compare", ["file_paths", "join_keys"]
        ),
        ("excel_join_compare", "diff"): _workbook_input_schema(
            "excel_join_compare", ["file_path_a", "file_path_b", "key_columns"]
        ),
    }
    schemas[("excel_analysis", "read")]["anyOf"] = [
        {"required": ["file_path"]},
        {"required": ["file_paths"]},
    ]
    native_fields = (
        "view",
        "table_id",
        "expected_sha256",
        "cursor",
        "row_range",
        "native_columns",
        "column_types",
        "offset",
        "max_rows",
    )
    for action in ("query", "statistics"):
        schema = deepcopy(_SPECIAL_INPUT_SCHEMAS[("excel_analysis", action)])
        # Keep query's oneOf and expression restrictions, and statistics'
        # existing verification fields; the public catalog owns native inputs.
        schema["properties"].update(
            {
                field: deepcopy(schemas[("excel_analysis", "read")]["properties"][field])
                for field in native_fields
            }
        )
        if action == "statistics":
            schema["properties"]["query_expression"] = deepcopy(
                _SPECIAL_INPUT_SCHEMAS[("excel_analysis", "query")]["properties"][
                    "query_expression"
                ]
            )
        schemas[("excel_analysis", action)] = schema
    schemas[("excel_join_compare", "join")]["properties"]["file_paths"].update(
        minItems=2, maxItems=2
    )
    for action, key in (("join", "join_keys"), ("diff", "key_columns")):
        schemas[("excel_join_compare", action)]["properties"][key]["minItems"] = 1
    employee = deepcopy(_SPECIAL_INPUT_SCHEMAS[("employee", "execute")])
    employee["allOf"] = [
        {
            "if": {
                "anyOf": [
                    {"required": [key], "properties": {key: {"const": WORKBOOK_WRITER}}}
                    for key in ("employee_id", "pack_id", "tool_name", "id")
                ]
            },
            "then": {"required": ["input"], "properties": {"input": WORKBOOK_WRITE_INPUT}},
        },
        {
            "if": {
                "anyOf": [
                    {"required": [key], "properties": {key: {"const": WORKBOOK_READER}}}
                    for key in ("employee_id", "pack_id", "tool_name", "id")
                ]
            },
            "then": {
                "required": ["input"],
                "properties": {
                    "input": {
                        "type": "object",
                        "anyOf": [
                            {
                                "required": [key],
                                "properties": {key: {"type": "string", "minLength": 1}},
                            }
                            for key in ("upload_id", "file_path", "path", "excel_path")
                        ],
                    }
                },
            },
        },
    ]
    schemas[("employee", "execute")] = employee
    return schemas
