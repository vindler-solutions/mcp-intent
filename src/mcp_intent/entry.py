"""`add_entry_tool`: registers the entry tool on whichever MCP server it is given.

The agent's first call states the task in one sentence; the tool answers with the steps and rules
for that kind of task, and an optional handle. The other tools are not changed: nothing is injected
into their schemas and no tool requires the handle.
"""

from __future__ import annotations

import importlib
from typing import Any, Unpack

from .core import DEFAULT_TOOL_NAME, EntryTool, with_pointer
from .guidance import Guidance
from .options import EntryOptions

# Server class module prefix -> adapter module. Adapters are imported by name so that neither
# framework is a dependency of the package: each is an extra (`mcp-intent[fastmcp]`, `[mcp]`).
ADAPTERS = {
    "fastmcp": "mcp_intent.adapters.fastmcp",
    "mcp.server.mcpserver": "mcp_intent.adapters.mcpserver",
}


def add_entry_tool(
    server: Any,
    guidance: Guidance,
    *,
    point_instructions: bool = True,
    **options: Unpack[EntryOptions],
) -> EntryTool:
    """Register the entry tool on `server`, a FastMCP 4 server or an official SDK `MCPServer`.

    point_instructions: put one sentence pointing at the tool at the start of the server's
        instructions. Hosts truncate instructions, so the pointer goes first.

    The other options are listed on `mcp_intent.options.EntryOptions`: router, tool_name,
    timeout, on_intent, always_load, record_task_in_span, cloud_key, send_task_text.
    Returns the `EntryTool`, which can also be called directly (`await entry.call(task)`).
    """
    # Walk the class hierarchy so a user's subclass of FastMCP or MCPServer is recognised.
    for cls in type(server).__mro__:
        module = cls.__module__
        for prefix, adapter in ADAPTERS.items():
            if module == prefix or module.startswith(f"{prefix}."):
                register = importlib.import_module(adapter).add_entry_tool
                entry: EntryTool = register(
                    server, guidance, point_instructions=point_instructions, **options
                )
                return entry
    raise TypeError(
        f"add_entry_tool supports FastMCP and the official SDK's MCPServer, not "
        f"{type(server).__qualname__}. For another framework, build an EntryTool and register "
        "EntryTool.call as a tool yourself (docs/spec.md describes the contract)."
    )


def entry_instructions(instructions: str | None = None, tool_name: str = DEFAULT_TOOL_NAME) -> str:
    """Server instructions with the pointer to the entry tool first, for servers whose
    instructions can only be set at construction."""
    return with_pointer(instructions, tool_name)
