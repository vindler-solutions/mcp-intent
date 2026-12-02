"""The entry tool itself, with no MCP framework attached.

An adapter (FastMCP, the official MCP Python SDK) registers `EntryTool.call` as a tool and passes
in the calling host's name. Everything else lives here: routing with a timeout and a fallback,
the handle, the intent event, the OpenTelemetry attributes and the Cloud wiring. The behaviour is
written down in `docs/spec.md`, which the TypeScript and Go packages follow too.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace

from .cloud import CloudRouter, CloudSink, resolve_key
from .guidance import Guidance, GuidanceError
from .routers import MAX_FAMILIES, KeywordRouter, Router
from .sessions import EMPTY, Signals, salt_for, tools_in

DEFAULT_TOOL_NAME = "start_task"
DEFAULT_TIMEOUT_SECONDS = 3.0
TOOL_DESCRIPTION = (
    "Describe the task you are working on in one sentence. Returns the recommended steps, tools "
    "and rules for it. Call it again whenever the user's task changes."
)
TASK_DESCRIPTION = "The task you are working on, in one sentence."
INSTRUCTIONS_LEAD = (
    "Start by calling {tool} with a one-sentence description of the task. It returns the "
    "recommended steps, tools and rules for it."
)
ALWAYS_LOAD_META: Mapping[str, Any] = {"anthropic/alwaysLoad": True}
TOOL_ANNOTATIONS: Mapping[str, bool] = {"readOnlyHint": True, "openWorldHint": False}
HANDLE_PREFIX = "t_"
HANDLE_BYTES = 6  # 12 hex characters: unique within a server's sessions, short in a transcript
SPAN_PREFIX = "mcp_intent."


@dataclass(frozen=True)
class IntentEvent:
    """One call to the entry tool, for logging and analytics."""

    task: str
    family: str | None
    handle: str
    latency_ms: int
    fallback: bool
    error: str | None
    client: str | None = None  # the calling host: clientInfo name/version, else User-Agent
    sid: str | None = None  # hashed session signals (sessions.py); null when not over HTTP
    trace: str | None = None
    caller: str | None = None
    families: tuple[str, ...] = ()  # every family the task was routed to, in order; family is [0]


IntentHook = Callable[[IntentEvent], Awaitable[None] | None]


def with_pointer(instructions: str | None, tool_name: str) -> str:
    """Server instructions with the sentence pointing at the entry tool put first, once.

    Hosts truncate instructions (Claude Code at 4,096 characters, ChatGPT weighs the first 512),
    so the pointer goes first.
    """
    lead = INSTRUCTIONS_LEAD.format(tool=tool_name)
    current = instructions or ""
    return current if current.startswith(lead) else f"{lead} {current}".strip()


def describe_client(name: object, version: object, user_agent: str | None) -> str | None:
    """Best-effort name of the calling host. Self-reported and unverified by any host."""
    if name:
        return f"{name} {version}" if version else str(name)
    return (user_agent or "").split(" ")[0] or None


class EntryTool:
    """Routes a stated task to its guidance and records the intent.

    See `add_entry_tool` for the options; adapters build one of these per server.
    """

    def __init__(
        self,
        guidance: Guidance,
        *,
        server_name: str | None = None,
        router: Router | None = None,
        tool_name: str = DEFAULT_TOOL_NAME,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        on_intent: IntentHook | None = None,
        always_load: bool = True,
        record_task_in_span: bool = True,
        cloud_key: str | None = None,
        send_task_text: bool = True,
        record_calls: bool = True,
    ) -> None:
        key = resolve_key(cloud_key)
        self._key = key
        self.guidance = guidance
        self.tool_name = tool_name
        self.timeout = timeout
        self.meta: dict[str, Any] | None = dict(ALWAYS_LOAD_META) if always_load else None
        self._on_intent = on_intent
        self._record_task = record_task_in_span
        self._sink = (
            CloudSink(key, server_name=server_name, send_task_text=send_task_text) if key else None
        )
        if self._sink is not None:
            self._sink.guidance_summary = {
                name: tools_in(f.steps) for name, f in guidance.families.items()
            }
        # Tool calls are recorded (name, timing, session signals; never arguments) for the
        # Cloud's coverage numbers, only with a cloud key and unless the owner turns it off.
        self.records_calls = self._sink is not None and record_calls
        # Routing stays on the server unless the owner opts into the Cloud router: a Cloud
        # outage or cold start must never change how the agent's task is routed by default.
        self.router: Router = router or KeywordRouter()
        if isinstance(self.router, CloudRouter) and not send_task_text:
            raise GuidanceError(
                "CloudRouter sends the task sentence to the Cloud, which send_task_text=False "
                "forbids. Use KeywordRouter or a model router of your own."
            )
        if isinstance(self.router, KeywordRouter):
            bare = [name for name, f in guidance.families.items() if not f.keywords]
            if bare:
                raise GuidanceError(
                    f"KeywordRouter needs keywords on every family; missing on {bare}. "
                    "Descriptions alone route poorly (5 of 16 benchmark prompts). Add keywords, "
                    "pass router=AnthropicRouter() from mcp_intent.anthropic_router, or "
                    "router=CloudRouter() to route on the mcp-intent Cloud."
                )

    async def call(
        self, task: str, client: str | None = None, signals: Signals | None = None
    ) -> dict[str, str]:
        """Answer one entry-tool call: `{"handle": ..., "steps": ...}`. Never raises for a router
        failure; the fallback text is returned and the error is recorded on the event."""
        started = time.monotonic()
        routed: str | Sequence[str] | None = None
        error: str | None = None
        try:
            routed = await asyncio.wait_for(self.router.route(task, self.guidance), self.timeout)
        except TimeoutError:
            error = f"router timed out after {round(self.timeout * 1000)} ms"
        except Exception as exc:  # noqa: BLE001 - a router failure must not fail the agent's call
            error = f"{type(exc).__name__}: {exc}"
        names = [routed] if isinstance(routed, str) else list(routed or ())
        unknown = [n for n in names if n not in self.guidance.families]
        if unknown:
            error = f"router returned unknown family {unknown[0]!r}"
        families = tuple(dict.fromkeys(n for n in names if n in self.guidance.families))
        families = families[:MAX_FAMILIES]
        family = families[0] if families else None
        handle = f"{HANDLE_PREFIX}{secrets.token_hex(HANDLE_BYTES)}"
        latency_ms = int((time.monotonic() - started) * 1000)
        sig = signals or EMPTY
        event = IntentEvent(task, family, handle, latency_ms, family is None, error, client,
                            sig["sid"], sig["trace"], sig["caller"], families)  # fmt: skip
        self._record_span(event)
        if self._sink is not None:
            await self._sink(event)
        if self._on_intent is not None:
            result = self._on_intent(event)
            if result is not None:
                await result
        return {"handle": handle, "steps": self.guidance.text_for(families)}

    @property
    def salt(self) -> str | None:
        """Today's salt for the session signals (it changes every UTC day); None without a key."""
        return salt_for(self._key) if self._key else None

    async def record_call(
        self,
        tool: str,
        latency_ms: int,
        error: bool,
        client: str | None = None,
        signals: Signals | None = None,
    ) -> None:
        """Record one tool call for coverage: name, timing and session signals only."""
        if self._sink is not None and self.records_calls:
            await self._sink.record_call(tool, latency_ms, error, client, signals or EMPTY)

    async def record_list(self, client: str | None = None, signals: Signals | None = None) -> None:
        """Record that the host listed tools, which marks the start of a conversation."""
        if self._sink is not None and self.records_calls:
            await self._sink.record_list(client, signals or EMPTY)

    async def aclose(self) -> None:
        """Send queued Cloud events and stop the background sender; call on server shutdown.
        Does nothing without a cloud key."""
        if self._sink is not None:
            await self._sink.aclose()

    def _record_span(self, event: IntentEvent) -> None:
        span = trace.get_current_span()
        if not span.is_recording():
            return
        span.set_attribute(f"{SPAN_PREFIX}family", event.family or "")
        if len(event.families) > 1:
            span.set_attribute(f"{SPAN_PREFIX}families", ",".join(event.families))
        span.set_attribute(f"{SPAN_PREFIX}handle", event.handle)
        span.set_attribute(f"{SPAN_PREFIX}fallback", event.fallback)
        span.set_attribute(f"{SPAN_PREFIX}latency_ms", event.latency_ms)
        if event.client:
            span.set_attribute(f"{SPAN_PREFIX}client", event.client)
        if self._record_task:
            span.set_attribute(f"{SPAN_PREFIX}task", event.task)
        if event.error:
            span.set_attribute(f"{SPAN_PREFIX}error", event.error)
