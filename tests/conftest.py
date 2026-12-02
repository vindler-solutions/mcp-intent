"""Shared fixtures: the cross-language cases and a server factory for each supported framework."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client as FastMCPClient
from fastmcp import FastMCP
from mcp import Client as SDKClient
from mcp.server.mcpserver import MCPServer

from mcp_intent import EntryTool, Guidance, add_entry_tool, entry_instructions

FIXTURES = Path(__file__).parent.parent / "spec" / "fixtures"
CASES: dict[str, Any] = json.loads((FIXTURES / "cases.json").read_text())
INSTRUCTIONS = "Shop back office."


def fixture_guidance() -> Guidance:
    return Guidance.from_yaml(FIXTURES / "guidance.yaml")


@dataclass
class Session:
    """What a test needs from a connected client, the same for every framework."""

    tools: dict[str, Any]
    instructions: str
    call: Callable[[str, dict[str, Any]], Any]


def build_fastmcp(**kwargs: Any) -> tuple[Any, EntryTool]:
    mcp = FastMCP("shop", instructions=INSTRUCTIONS)

    @mcp.tool
    def create_order(customer_id: str) -> str:
        return "ok"

    return mcp, add_entry_tool(mcp, fixture_guidance(), **kwargs)


def build_mcpserver(**kwargs: Any) -> tuple[Any, EntryTool]:
    pointed = kwargs.get("point_instructions", True)
    tool_name = kwargs.get("tool_name", "start_task")
    text = entry_instructions(INSTRUCTIONS, tool_name) if pointed else INSTRUCTIONS
    mcp = MCPServer("shop", instructions=text)

    @mcp.tool()
    def create_order(customer_id: str) -> str:
        return "ok"

    return mcp, add_entry_tool(mcp, fixture_guidance(), **kwargs)


@asynccontextmanager
async def fastmcp_session(server: Any) -> AsyncIterator[Session]:
    async with FastMCPClient(server) as client:
        tools = {t.name: t for t in await client.list_tools()}

        async def call(name: str, args: dict[str, Any]) -> Any:
            return (await client.call_tool(name, args)).structured_content

        yield Session(tools, client.instructions or "", call)


@asynccontextmanager
async def mcpserver_session(server: Any) -> AsyncIterator[Session]:
    async with SDKClient(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}

        async def call(name: str, args: dict[str, Any]) -> Any:
            return (await client.call_tool(name, args)).structured_content

        yield Session(tools, client.instructions or "", call)


FRAMEWORKS = {
    "fastmcp": (build_fastmcp, fastmcp_session),
    "mcpserver": (build_mcpserver, mcpserver_session),
}


@pytest.fixture(params=list(FRAMEWORKS))
def framework(request: pytest.FixtureRequest) -> tuple[Any, Any]:
    return FRAMEWORKS[request.param]
