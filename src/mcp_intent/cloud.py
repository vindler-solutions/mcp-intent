"""mcp-intent Cloud: send intent events to a hosted dashboard, and route tasks without a model key.

Both are opt-in. Nothing here runs unless the server owner passes a Cloud API key (or sets
`MCP_INTENT_API_KEY`). A Cloud failure is logged and never fails the agent's call.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx2 as httpx

from .guidance import Guidance
from .routers import MAX_FAMILIES, KeywordRouter

if TYPE_CHECKING:
    from .core import IntentEvent

log = logging.getLogger("mcp_intent.cloud")

API_KEY_ENV = "MCP_INTENT_API_KEY"
ENDPOINT_ENV = "MCP_INTENT_ENDPOINT"
DEFAULT_ENDPOINT = "https://app.mcp-intent.com"
FLUSH_INTERVAL_SECONDS = 2.0  # how long an event may wait before it is sent
MAX_BATCH = 200  # events per request; the Cloud accepts up to 500
MAX_QUEUE = 10_000  # events held while the Cloud is unreachable, then new ones are dropped
SEND_TIMEOUT_SECONDS = 5.0
ROUTE_TIMEOUT_SECONDS = 2.5  # inside the entry tool's own timeout (3 s by default)
ROUTE_CONNECT_SECONDS = 1.0  # an unreachable Cloud fails fast
CIRCUIT_OPEN_SECONDS = 60  # after the Cloud is unreachable or refuses, route locally this long
CIRCUIT_STATUSES = frozenset({401, 403, 429, 503})  # answers that will repeat; a 502 is one-off
RATE_LIMIT_PAUSE_SECONDS = 600  # after a daily-limit answer, hold events this long
PAUSE_CHECK_SECONDS = 30
MAX_TASK_CHARS = 1_000


def resolve_key(api_key: str | None) -> str | None:
    return api_key or os.environ.get(API_KEY_ENV) or None


def resolve_endpoint(endpoint: str | None) -> str:
    return (endpoint or os.environ.get(ENDPOINT_ENV) or DEFAULT_ENDPOINT).rstrip("/")


class CloudSink:
    """Batches intent events and posts them to the Cloud in the background.

    Use it as `on_intent`, or let `add_entry_tool(cloud_key=...)` wire it for you.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        endpoint: str | None = None,
        server_name: str | None = None,
        send_task_text: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        key = resolve_key(api_key)
        if not key:
            raise ValueError(f"CloudSink needs an API key: pass api_key or set {API_KEY_ENV}")
        self._key = key
        self._endpoint = resolve_endpoint(endpoint)
        self.server_name = server_name
        self._send_task_text = send_task_text
        self._transport = transport
        self._queue: list[dict[str, Any]] = []
        # One worker per event loop: an asyncio.Event or client made on one loop cannot be used
        # from another (servers and tests may run several loops over a process's life).
        self._worker: asyncio.Task[None] | None = None
        self._worker_loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._paused_until = 0.0
        self._dropped = 0
        # Family name -> tool names its steps mention; sent once so the Cloud can infer the
        # family of sessions that never called the entry tool. Never steps or rules.
        self.guidance_summary: dict[str, list[str]] | None = None
        self._summary_sent = False

    async def __call__(self, event: IntentEvent) -> None:
        item = asdict(event)
        item["ts"] = datetime.now(UTC).isoformat()
        item["server"] = self.server_name
        item["task"] = item["task"][:MAX_TASK_CHARS] if self._send_task_text else None
        self._enqueue(item)

    async def record_call(
        self,
        tool: str,
        latency_ms: int,
        error: bool,
        client: str | None,
        signals: Mapping[str, str | None],
    ) -> None:
        """Queue one tool-call record: name, timing, host and hashed session signals."""
        self._enqueue({
            "kind": "call", "ts": datetime.now(UTC).isoformat(), "tool": tool,
            "latency_ms": latency_ms, "error": "error" if error else None, "client": client,
            "server": self.server_name, **signals,
        })  # fmt: skip

    async def record_list(self, client: str | None, signals: Mapping[str, str | None]) -> None:
        """Queue a marker that the host listed tools: hosts do it when a conversation starts."""
        self._enqueue({
            "kind": "list", "ts": datetime.now(UTC).isoformat(), "client": client,
            "server": self.server_name, **signals,
        })  # fmt: skip

    def _enqueue(self, item: dict[str, Any]) -> None:
        if len(self._queue) >= MAX_QUEUE:
            self._dropped += 1
            if self._dropped == 1 or self._dropped % 1000 == 0:
                log.error("mcp-intent cloud queue full; %d events dropped so far", self._dropped)
            return
        self._queue.append(item)
        self._ensure_worker()
        if len(self._queue) >= MAX_BATCH and self._wake is not None:
            self._wake.set()

    def _ensure_worker(self) -> None:
        loop = asyncio.get_running_loop()
        alive = (
            self._worker is not None
            and not self._worker.done()
            and self._worker_loop is loop
            and not loop.is_closed()
        )
        if not alive:
            self._wake = asyncio.Event()
            self._worker_loop = loop
            self._worker = loop.create_task(self._run())

    async def _run(self) -> None:
        wake = self._wake
        if wake is None:
            return
        async with httpx.AsyncClient(
            base_url=self._endpoint,
            timeout=SEND_TIMEOUT_SECONDS,
            transport=self._transport,
            headers={"Authorization": f"Bearer {self._key}"},
        ) as client:
            while self._queue:
                try:
                    await asyncio.wait_for(wake.wait(), FLUSH_INTERVAL_SECONDS)
                except TimeoutError:
                    pass
                wake.clear()
                pause = self._paused_until - time.monotonic()
                if pause > 0:
                    await asyncio.sleep(min(pause, PAUSE_CHECK_SECONDS))
                    continue
                await self._send(client)
        # Normal exit only: events queued while the client was closing would otherwise wait for
        # the next call. Not in a `finally`, so cancellation at shutdown and finalisation of an
        # abandoned task (no running loop) never start a new worker.
        if self._queue and asyncio.current_task() is self._worker:
            self._worker = None
            self._ensure_worker()

    async def _send(self, client: httpx.AsyncClient, *, retry_pause: bool = True) -> None:
        batch, self._queue = self._queue[:MAX_BATCH], self._queue[MAX_BATCH:]
        try:
            body: dict[str, Any] = {"events": batch}
            if self.guidance_summary is not None and not self._summary_sent:
                body["guidance"] = self.guidance_summary
            response = await client.post("/v1/events", json=body)
        except httpx.HTTPError as exc:
            log.error("mcp-intent cloud unreachable, %d events kept for retry: %s", len(batch), exc)
            self._queue = batch + self._queue
            if retry_pause:
                await asyncio.sleep(FLUSH_INTERVAL_SECONDS)
            return
        except BaseException:
            self._queue = batch + self._queue  # cancelled at shutdown: keep the batch
            raise
        if response.status_code == 429:
            self._paused_until = time.monotonic() + RATE_LIMIT_PAUSE_SECONDS
            log.error("mcp-intent cloud daily limit reached; %d events held, retrying in %d min",
                      len(batch), RATE_LIMIT_PAUSE_SECONDS // 60)  # fmt: skip
            self._queue = batch + self._queue
        elif response.status_code >= 500:
            log.error("mcp-intent cloud answered %s, %d events kept for retry",
                      response.status_code, len(batch))  # fmt: skip
            self._queue = batch + self._queue
            if retry_pause:
                await asyncio.sleep(FLUSH_INTERVAL_SECONDS)
        elif response.status_code >= 400:
            # A 4xx will not succeed on retry (bad key, malformed batch): drop it loudly.
            log.error("mcp-intent cloud rejected %d events with %s: %s",
                      len(batch), response.status_code, response.text[:200])  # fmt: skip
        else:
            self._summary_sent = True

    async def flush(self) -> None:
        """Send what is queued now, stopping at the first batch kept for retry (for tests and
        clean shutdowns; it never waits out an outage or a daily-limit pause)."""
        async with httpx.AsyncClient(
            base_url=self._endpoint,
            timeout=SEND_TIMEOUT_SECONDS,
            transport=self._transport,
            headers={"Authorization": f"Bearer {self._key}"},
        ) as client:
            while self._queue and time.monotonic() >= self._paused_until:
                before = len(self._queue)
                await self._send(client, retry_pause=False)
                if len(self._queue) >= before:
                    return
        # Queue empty: let the background worker see it and finish, so none outlives the loop.
        worker = self._worker
        if worker is not None and self._worker_loop is asyncio.get_running_loop():
            if self._wake is not None:
                self._wake.set()
            await worker

    async def aclose(self) -> None:
        """Flush, then stop the background worker. Call it when the server shuts down; events
        still held (Cloud down or over its daily limit) are logged as dropped."""
        await self.flush()
        worker, self._worker = self._worker, None
        if worker is not None and not worker.done():
            worker.cancel()
            if self._worker_loop is asyncio.get_running_loop():
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
        if self._queue:
            log.error("mcp-intent cloud closed with %d events unsent", len(self._queue))
            self._queue = []


class CloudRouter:
    """Routes the stated task on the Cloud, so the server needs no model key of its own.

    Sends the task and the families' names, descriptions and keywords; the steps and rules stay
    on the server. When the Cloud fails, the keyword router answers instead, and the Cloud is
    skipped for a minute so a Cloud outage does not add a timeout to every call.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        endpoint: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        key = resolve_key(api_key)
        if not key:
            raise ValueError(f"CloudRouter needs an API key: pass api_key or set {API_KEY_ENV}")
        self._key = key
        self._endpoint = resolve_endpoint(endpoint)
        self._transport = transport
        self._fallback = KeywordRouter()
        self._skip_until = 0.0

    async def route(self, task: str, guidance: Guidance) -> str | list[str] | None:
        if time.monotonic() < self._skip_until:
            return await self._fallback.route(task, guidance)
        families = [
            {"name": f.name, "when": f.when, "keywords": list(f.keywords)}
            for f in guidance.families.values()
        ]
        try:
            # A client per call: routing happens once per agent session, and a pooled client
            # would be tied to the event loop that created it.
            async with httpx.AsyncClient(
                base_url=self._endpoint,
                timeout=httpx.Timeout(ROUTE_TIMEOUT_SECONDS, connect=ROUTE_CONNECT_SECONDS),
                transport=self._transport,
                headers={"Authorization": f"Bearer {self._key}"},
            ) as client:
                response = await client.post(
                    "/v1/route", json={"task": task[:MAX_TASK_CHARS], "families": families}
                )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if status is None or status in CIRCUIT_STATUSES:
                # Unreachable, over its limit or not configured: stop asking for a while.
                self._skip_until = time.monotonic() + CIRCUIT_OPEN_SECONDS
            log.error("mcp-intent cloud routing failed (%s), keyword routing answered: %s",
                      status or "network", exc)  # fmt: skip
            return await self._fallback.route(task, guidance)
        try:
            body = response.json()
        except ValueError as exc:  # a 200 that is not JSON: answer locally, as for any failure
            log.error("mcp-intent cloud routing answer unreadable, keyword routing answered: %s",
                      exc)  # fmt: skip
            return await self._fallback.route(task, guidance)
        if not isinstance(body, dict):
            return None
        names = body.get("families")
        if not isinstance(names, list):  # a Cloud from before multi-family routing
            names = [body["family"]] if isinstance(body.get("family"), str) else []
        known = [n for n in names if isinstance(n, str) and n in guidance.families]
        return list(dict.fromkeys(known))[:MAX_FAMILIES]
