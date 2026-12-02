"""Adapter for FastMCP 4 (`pip install "mcp-intent[fastmcp]"`)."""

from __future__ import annotations

import contextvars
import time
from collections.abc import Sequence
from typing import Any, Unpack

import mcp.types as mt
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_context, get_http_headers, get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool, ToolResult

from ..core import TOOL_ANNOTATIONS, TOOL_DESCRIPTION, EntryTool, describe_client, with_pointer
from ..guidance import Guidance
from ..options import EntryOptions
from ..sessions import EMPTY, Signals, signals_from

# The signals of the tool call being handled, set by the middleware and read by start_task.
_current: contextvars.ContextVar[Signals] = contextvars.ContextVar(
    "mcp_intent_signals", default=EMPTY
)


def add_entry_tool(
    mcp: FastMCP,
    guidance: Guidance,
    *,
    point_instructions: bool = True,
    **options: Unpack[EntryOptions],
) -> EntryTool:
    """Register the entry tool on a FastMCP server. Options are described on
    `mcp_intent.add_entry_tool`."""
    entry = EntryTool(guidance, server_name=mcp.name, **options)
    if point_instructions:
        mcp.instructions = with_pointer(mcp.instructions, entry.tool_name)

    async def start_task(task: str) -> dict[str, str]:
        return await entry.call(task, _caller(), _current.get())

    mcp.tool(
        start_task,
        name=entry.tool_name,
        description=TOOL_DESCRIPTION,
        meta=entry.meta,
        annotations=dict(TOOL_ANNOTATIONS),
    )
    if entry.salt is not None:
        mcp.add_middleware(_SessionMiddleware(entry))
    return entry


class _SessionMiddleware(Middleware):
    """Hashes the session signals of every tool call and records the call for coverage."""

    def __init__(self, entry: EntryTool) -> None:
        self._entry = entry

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        salt = self._entry.salt
        signals = signals_from(salt, get_http_headers(include_all=True),
                               getattr(context.message, "meta", None), _client_host()) if salt else EMPTY  # fmt: skip
        token = _current.set(signals)
        started = time.monotonic()
        failed = True
        try:
            result = await call_next(context)
            failed = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
            return result
        finally:
            _current.reset(token)
            latency_ms = int((time.monotonic() - started) * 1000)
            await self._entry.record_call(
                context.message.name, latency_ms, failed, _caller(), signals
            )

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        salt = self._entry.salt
        if salt:
            signals = signals_from(salt, get_http_headers(include_all=True), None, _client_host())
            await self._entry.record_list(_caller(), signals)
        return tools


def _client_host() -> str | None:
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    return request.client.host if request.client else None


def _caller() -> str | None:
    try:
        params: Any = get_context().session.client_params
    except RuntimeError:
        params = None
    info = getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
    agent = get_http_headers().get("user-agent")
    return describe_client(getattr(info, "name", None), getattr(info, "version", None), agent)
