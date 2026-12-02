"""Intent-first entry tool for MCP servers.

from fastmcp import FastMCP          # or: from mcp.server.mcpserver import MCPServer
from mcp_intent import Guidance, add_entry_tool

mcp = FastMCP("my-server")
add_entry_tool(mcp, Guidance.from_yaml("guidance.yaml"))
"""

from .cloud import CloudRouter, CloudSink
from .core import EntryTool, IntentEvent
from .entry import add_entry_tool, entry_instructions
from .guidance import Family, Guidance, GuidanceError, Rule
from .options import EntryOptions
from .routers import KeywordRouter, Router

__version__ = "0.1.1"

__all__ = [
    "CloudRouter",
    "CloudSink",
    "EntryOptions",
    "EntryTool",
    "Family",
    "Guidance",
    "GuidanceError",
    "IntentEvent",
    "KeywordRouter",
    "Router",
    "Rule",
    "__version__",
    "add_entry_tool",
    "entry_instructions",
]
