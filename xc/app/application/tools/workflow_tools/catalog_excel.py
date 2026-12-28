"""Workbook parameter schemas consumed by the canonical ToolActionSpecV2 catalog."""

from __future__ import annotations

from json import loads
from typing import Any

from xcagi_core import workbook_tools

from app.domain.excel import EXCEL_HEADER_ROW


def excel_tool_specs() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = loads(workbook_tools())
    for tool in tools:
        fields = tool["function"]["parameters"]["properties"]
        if "header_row" in fields:
            fields["header_row"] = EXCEL_HEADER_ROW
    return tools
