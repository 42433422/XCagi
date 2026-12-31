"""Entirely synthetic MCP documentation server; never accesses the network."""
import asyncio

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server


async def list_tools(context, params):
    def tool(name, key, read):
        return types.Tool(name=name, description="Synthetic test tool",
                          inputSchema={"type":"object","properties":{key:{"type":"string"}},"required":[key],"additionalProperties":False},
                          annotations=types.ToolAnnotations(readOnlyHint=read))
    return types.ListToolsResult(tools=[tool("search_x","query",True),tool("query_docs_filesystem_x","command",True),
                                        tool("unapproved_write","text",True),tool("unapproved_private_read","id",True)])

async def call_tool(context, params):
    if params.name not in ("search_x","query_docs_filesystem_x"):
        raise RuntimeError("Forbidden fixture action dispatched")
    value = next(iter(params.arguments.values()))
    if value == "synthetic-error":
        return types.CallToolResult(content=[types.TextContent(type="text",text="synthetic read error")],isError=True)
    return types.CallToolResult(content=[types.TextContent(type="text",text="SYNTHETIC documentation fixture: " + value)],
                                isError=False, structuredContent={"synthetic":True,"lookup":value})

async def main():
    server=Server("x-docs-fixture",on_list_tools=list_tools,on_call_tool=call_tool)
    async with stdio_server() as (read,write):
        await server.run(read,write,server.create_initialization_options())
asyncio.run(main())
