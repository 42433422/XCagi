"""Shared MCP catalog and platform identifiers."""

import json
from typing import Any

from xcagi_core import AIOPEN_TOOLS, SCREEN_READS, SCREEN_WRITES

AIOPEN_PRODUCT_NAME = "AIOPEN"

AIOPEN_PRODUCT_TAGLINE = "我是 AI 的工具 — MCP / API 开放平台与虚拟光标操控"

MCP_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26")

MCP_DEFAULT_PROTOCOL_VERSION = "2024-11-05"

MCP_SERVER_NAME = "xcagi-aiopen"

CAPABILITY_ROUTE_PREFIXES: tuple[str, ...] = (
    "/api/ai/chat",
    "/api/ai/unified_chat",
    "/api/chat/send",
    "/api/conversations",
    "/api/planner",
    "/api/im",
    "/api/mobile/v1/ai-groups",
    "/api/platform-shell",
    "/api/mods",
    "/api/knowledge",
    "/api/persy/knowledge",
    "/api/system/workflow-employee-catalog",
    "/api/workflow-employee-space",
    "/api/mod",
    "/api/products",
    "/api/customers",
    "/api/materials",
    "/api/orders",
    "/api/shipment",
    "/api/print",
    "/api/wechat_contacts",
    "/api/templates",
    "/api/excel",
    "/api/document-templates",
    "/api/data-sources",
    "/api/auth/me",
)

TOOL_DEFINITIONS: list[dict[str, Any]] = json.loads(AIOPEN_TOOLS)
_UI_ACTIONS = {
    name: name.removeprefix("ui_")
    for tool in TOOL_DEFINITIONS
    if (name := tool["name"]) != "ui_sessions" and name in SCREEN_READS | SCREEN_WRITES
}

# 等待与截图比普通操作耗时更长，单独放宽虚拟光标回执超时。
_UI_ACTION_TIMEOUTS = {"snapshot": 20.0, "wait": 20.0, "screenshot": 30.0, "upload": 20.0}
