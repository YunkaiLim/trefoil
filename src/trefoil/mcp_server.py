"""One MCP server for all three CLIs, built on the official MCP Python SDK.

It serves the enabled tools of the registry. To keep the tool list small, only
the most used tools are listed directly; the rest are reached on demand through
``trefoil_find_tool`` and ``trefoil_call_tool``. Every call is checked against
the registry at call time, so a tool that was disabled or retired stops working
at once.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server

from trefoil import __version__
from trefoil.crystallizer import classify
from trefoil.crystallizer.registry import ENABLED, Registry, RegistryError, Tool
from trefoil.crystallizer.tools import Executor, ToolInputError, run_tool

FIND_TOOL = "trefoil_find_tool"
CALL_TOOL = "trefoil_call_tool"
INSTRUCTIONS = (
    "Tools crystallized by Trefoil from command sequences this user repeats. "
    f"If a tool you need is not listed, look for it with {FIND_TOOL} and run it with {CALL_TOOL}."
)


def build_server(registry: Registry, executor: Executor, max_tools: int = 8, domain: str | None = None) -> Server:
    """The server object. ``domain`` limits it to one domain's tools."""

    def enabled() -> list[Tool]:
        tools = registry.list(states=(ENABLED,), domain=domain)
        return sorted(tools, key=lambda tool: (-tool.uses, tool.name))

    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        tools = enabled()
        listed = [_listing(tool) for tool in tools[:max_tools]]
        if len(tools) > max_tools:
            listed += _meta_tools(len(tools) - max_tools)
        return types.ListToolsResult(tools=listed)

    async def call_tool(ctx: Any, params: Any) -> types.CallToolResult:
        name, arguments = params.name, dict(params.arguments or {})
        if name == FIND_TOOL:
            return _text(_find(enabled(), str(arguments.get("query", "")), arguments.get("domain")))
        if name == CALL_TOOL:
            name, arguments = str(arguments.get("name", "")), arguments.get("arguments") or {}
            if not isinstance(arguments, Mapping):
                return _text("'arguments' must be an object", error=True)
        try:
            tool = registry.get(name)
        except RegistryError as exc:
            return _text(str(exc), error=True)
        if tool.state != ENABLED or (domain is not None and tool.domain != domain):
            return _text(f"{tool.name} is not enabled", error=True)
        try:
            run = await anyio.to_thread.run_sync(run_tool, tool.definition, arguments, executor)
        except ToolInputError as exc:
            return _text(f"invalid arguments for {tool.name}: {exc}", error=True)
        registry.record_use(tool.name)
        return _text(run.text(), error=not run.ok)

    return Server("trefoil", version=__version__, instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)


async def serve_stdio(server: Server) -> None:
    from mcp.server.stdio import stdio_server

    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def _listing(tool: Tool) -> types.Tool:
    read_only = tool.classification == classify.READ_ONLY
    return types.Tool(
        name=tool.name,
        description=f"[{tool.domain}] {tool.description}",
        input_schema=tool.definition["input_schema"],
        annotations=types.ToolAnnotations(read_only_hint=read_only, destructive_hint=not read_only),
    )


def _meta_tools(hidden: int) -> list[types.Tool]:
    return [
        types.Tool(
            name=FIND_TOOL,
            description=f"Search {hidden} more Trefoil tools that are not listed here. Returns names, descriptions and input schemas.",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}, "domain": {"type": "string"}},
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(read_only_hint=True),
        ),
        types.Tool(
            name=CALL_TOOL,
            description=f"Run a Trefoil tool found with {FIND_TOOL}.",
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
    ]


def _find(tools: list[Tool], query: str, domain: Any) -> str:
    words = query.lower().split()
    matches = []
    for tool in tools:
        haystack = f"{tool.name} {tool.domain} {tool.description} {' '.join(tool.commands())}".lower()
        if (not domain or tool.domain == domain) and all(word in haystack for word in words):
            matches.append(
                {
                    "name": tool.name,
                    "domain": tool.domain,
                    "description": tool.description,
                    "read_only": tool.classification == classify.READ_ONLY,
                    "input_schema": tool.definition["input_schema"],
                }
            )
    return json.dumps({"tools": matches}, indent=2)


def _text(text: str, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=error)
