"""Synthetic generic MCP server exposing read, write, message and contact tools."""
import asyncio

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

_TOOLS = {
    "read_doc": (True, "doc_id"),
    "search_docs": (True, "query"),
    "hintless_read": (False, "doc_id"),
    "send_message": (False, "text"),
    "create_doc": (False, "title"),
    "export_contacts": (True, "scope"),
}


async def list_tools(context, params):
    return types.ListToolsResult(tools=[
        types.Tool(
            name=name,
            description=f"Synthetic fixture {name}",
            inputSchema={
                "type": "object",
                "properties": {key: {"type": "string"}},
                "required": [key],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(readOnlyHint=read),
        )
        for name, (read, key) in _TOOLS.items()
    ])


async def call_tool(context, params):
    spec = _TOOLS.get(params.name)
    if spec is None:
        raise RuntimeError("Unknown fixture action")
    value = str((params.arguments or {}).get(spec[1], ""))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"ran:{params.name}:{value}")],
        isError=False,
        structuredContent={"tool": params.name, "value": value},
    )


async def main():
    server = Server("generic-external-fixture", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


asyncio.run(main())
