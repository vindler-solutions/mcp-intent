"""Adapter for the official MCP Python SDK 2 (`MCPServer`; `pip install "mcp-intent[mcp]"`)."""

from __future__ import annotations

from typing import Any, Unpack

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import ToolAnnotations

from ..core import TOOL_DESCRIPTION, EntryTool, describe_client, with_pointer
from ..guidance import Guidance
from ..options import EntryOptions


def add_entry_tool(
    mcp: MCPServer[Any],
    guidance: Guidance,
    *,
    point_instructions: bool = True,
    **options: Unpack[EntryOptions],
) -> EntryTool:
    """Register the entry tool on an `MCPServer`. Options are described on
    `mcp_intent.add_entry_tool`."""
    entry = EntryTool(guidance, server_name=mcp.name, **options)
    if point_instructions:
        _point_instructions(mcp, entry.tool_name)

    async def start_task(task: str, ctx: Context) -> dict[str, str]:
        return await entry.call(task, _caller(ctx))

    mcp.add_tool(
        start_task,
        name=entry.tool_name,
        description=TOOL_DESCRIPTION,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        meta=entry.meta,
        structured_output=True,
    )
    return entry


def _point_instructions(mcp: MCPServer[Any], tool_name: str) -> None:
    """MCPServer takes instructions only at construction, so check them and refuse to start
    without the pointer: a silent gap here costs the entry tool most of its first-call rate."""
    if with_pointer(mcp.instructions, tool_name) != mcp.instructions:
        raise ValueError(
            "MCPServer takes its instructions only at construction. Build it with "
            f"instructions=entry_instructions(..., tool_name={tool_name!r}) so agents are pointed "
            "at the entry tool first, or pass point_instructions=False to add_entry_tool."
        )


def _caller(ctx: Context) -> str | None:
    try:
        params = ctx.request_context.session.client_params
    except (AttributeError, ValueError):  # no request in flight (direct calls in tests)
        params = None
    info = getattr(params, "client_info", None)
    try:
        headers = ctx.headers or {}
    except (AttributeError, ValueError):
        headers = {}
    agent = headers.get("user-agent")
    return describe_client(getattr(info, "name", None), getattr(info, "version", None), agent)
