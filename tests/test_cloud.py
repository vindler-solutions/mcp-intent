from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx2 as httpx
import pytest
from fastmcp import Client, FastMCP

from mcp_intent import (
    CloudRouter,
    CloudSink,
    Guidance,
    GuidanceError,
    IntentEvent,
    add_entry_tool,
)

GUIDANCE = Guidance.from_mapping(
    {
        "families": {
            "refund": {"when": "a customer wants money back", "steps": "1. create_return"},
            "new_order": {"when": "placing an order", "steps": "1. create_order"},
        },
        "fallback": "Read before you write.",
    }
)


class FakeCloud:
    """Records what the SDK sends and answers like the Cloud."""

    def __init__(self, status: int = 200, family: str | None = "refund") -> None:
        self.status, self.family = status, family
        self.batches: list[list[dict[str, Any]]] = []
        self.routes: list[dict[str, Any]] = []
        self.auth: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.auth.append(request.headers.get("authorization", ""))
        body = json.loads(request.content)
        if request.url.path == "/v1/events":
            self.batches.append(body["events"])
            return httpx.Response(self.status, json={"accepted": len(body["events"])})
        self.routes.append(body)
        return httpx.Response(self.status, json={"family": self.family})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def event(task: str = "refund order 7") -> IntentEvent:
    return IntentEvent(task, "refund", "t_1", 12, False, None, "claude-code 2.1")


async def test_sink_sends_batch_with_key_and_server() -> None:
    cloud = FakeCloud()
    sink = CloudSink("mi_test", server_name="shop", transport=cloud.transport())
    await sink(event())
    await sink(event("second"))
    await sink.flush()
    assert cloud.auth[0] == "Bearer mi_test"
    sent = cloud.batches[0]
    assert [e["task"] for e in sent] == ["refund order 7", "second"]
    assert sent[0]["server"] == "shop" and sent[0]["client"] == "claude-code 2.1"
    assert sent[0]["family"] == "refund" and "ts" in sent[0]


async def test_sink_can_withhold_task_text() -> None:
    cloud = FakeCloud()
    sink = CloudSink("mi_test", send_task_text=False, transport=cloud.transport())
    await sink(event())
    await sink.flush()
    assert cloud.batches[0][0]["task"] is None
    assert cloud.batches[0][0]["family"] == "refund"


async def test_sink_drops_rejected_batch_without_raising(caplog: pytest.LogCaptureFixture) -> None:
    cloud = FakeCloud(status=401)
    sink = CloudSink("mi_bad", transport=cloud.transport())
    await sink(event())
    await sink.flush()
    assert "rejected" in caplog.text


def test_sink_needs_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_INTENT_API_KEY", raising=False)
    with pytest.raises(ValueError):
        CloudSink()


async def test_router_sends_families_not_steps() -> None:
    cloud = FakeCloud(family="refund")
    router = CloudRouter("mi_test", transport=cloud.transport())
    assert await router.route("money back please", GUIDANCE) == ["refund"]
    sent = cloud.routes[0]
    assert sent["task"] == "money back please"
    assert {f["name"] for f in sent["families"]} == {"refund", "new_order"}
    assert "steps" not in json.dumps(sent)


async def test_router_ignores_unknown_family() -> None:
    cloud = FakeCloud(family="delete_everything")
    router = CloudRouter("mi_test", transport=cloud.transport())
    assert await router.route("x", GUIDANCE) == []


async def test_entry_tool_with_cloud_key_routes_and_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = FakeCloud(family="new_order")
    real_client = httpx.AsyncClient

    def patched(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = cloud.transport()
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    mcp = FastMCP("shop")
    add_entry_tool(mcp, GUIDANCE, cloud_key="mi_test", router=CloudRouter("mi_test"))
    async with Client(mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert "ctx" not in json.dumps(tools["start_task"].input_schema)
        result = await client.call_tool("start_task", {"task": "order 5 filters"})
    assert "create_order" in json.dumps(result.structured_content)
    for _ in range(50):  # the sink sends in the background, within its flush interval
        if cloud.batches:
            break
        await asyncio.sleep(0.1)
    intents = [e for b in cloud.batches for e in b if e.get("kind", "intent") == "intent"]
    assert intents and intents[0]["family"] == "new_order"
    assert intents[0]["server"] == "shop"


def test_cloud_key_alone_keeps_routing_local() -> None:
    # GUIDANCE has no keywords, so the local keyword router refuses it: proof the key alone did not
    # pick the Cloud router.
    with pytest.raises(GuidanceError, match="KeywordRouter needs keywords"):
        add_entry_tool(FastMCP("shop"), GUIDANCE, cloud_key="mi_test")


def test_cloud_router_refused_when_task_text_stays_local() -> None:
    with pytest.raises(GuidanceError, match="send_task_text=False"):
        add_entry_tool(FastMCP("shop"), GUIDANCE, cloud_key="mi_test",
                       router=CloudRouter("mi_test"), send_task_text=False)  # fmt: skip


def test_sink_survives_a_second_event_loop() -> None:
    cloud = FakeCloud()
    sink = CloudSink("mi_test", transport=cloud.transport())

    async def one(task: str) -> None:
        await sink(event(task))
        await sink.flush()

    asyncio.run(one("first loop"))
    asyncio.run(one("second loop"))
    assert [b[0]["task"] for b in cloud.batches] == ["first loop", "second loop"]


async def test_sink_holds_events_after_daily_limit() -> None:
    cloud = FakeCloud(status=429)
    sink = CloudSink("mi_test", transport=cloud.transport())
    await sink(event())
    sink._wake.set()  # type: ignore[union-attr]
    for _ in range(30):
        if cloud.batches:
            break
        await asyncio.sleep(0.1)
    assert len(cloud.batches) == 1 and len(sink._queue) == 1  # held, not resent every 2 s
    assert sink._worker is not None
    sink._worker.cancel()


async def test_router_falls_back_to_keywords_when_cloud_fails() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    guidance = Guidance.from_mapping(
        {
            "families": {
                "refund": {"when": "money back", "keywords": ["refund"], "steps": "1. x"},
                "new_order": {"when": "an order", "keywords": ["order for"], "steps": "1. y"},
            }
        }
    )
    router = CloudRouter("mi_test", transport=httpx.MockTransport(down))
    assert await router.route("please refund this", guidance) == "refund"
    assert await router.route("an order for Pinecrest", guidance) == "new_order"  # circuit open


def test_withheld_task_text_keeps_routing_local() -> None:
    mcp = FastMCP("shop")
    with pytest.raises(GuidanceError):  # keyword routing needs keywords; nothing is sent
        add_entry_tool(mcp, GUIDANCE, cloud_key="mi_test", send_task_text=False)


async def test_router_falls_back_on_unreadable_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not json</html>")

    router = CloudRouter("k", transport=httpx.MockTransport(handler))
    keyed = Guidance.from_mapping(
        {"families": {"refund": {"when": "money back", "keywords": ["refund"], "steps": "1."}}}
    )
    assert await router.route("refund it", keyed) == "refund"


async def test_flush_returns_during_an_outage() -> None:
    cloud = FakeCloud(status=503)
    sink = CloudSink("k", transport=cloud.transport())
    await sink(event())
    await asyncio.wait_for(sink.flush(), 2)
    assert len(cloud.batches) == 1


def test_abandoned_worker_finalises_quietly() -> None:
    """A worker left pending when its loop closes is finalised later with no loop running; its
    cleanup must not raise (it used to, as an unraisable RuntimeError during garbage collection)."""
    sink = CloudSink("k", transport=FakeCloud(status=429).transport())
    loop = asyncio.new_event_loop()

    async def leave_paused() -> asyncio.Task[None]:
        await sink(event())
        await sink.flush()  # gets the 429: the worker now waits out the pause
        assert sink._worker is not None
        return sink._worker

    worker = loop.run_until_complete(leave_paused())
    loop.close()
    assert not worker.done()
    worker.get_coro().close()  # what finalisation does; must not raise


async def test_cancelled_worker_does_not_restart() -> None:
    sink = CloudSink("k", transport=FakeCloud(status=503).transport())
    await sink(event())
    worker = sink._worker
    assert worker is not None
    await asyncio.sleep(0.05)  # let the worker start and wait on its flush interval
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert sink._worker is worker  # no replacement started during cancellation


async def test_aclose_stops_the_worker() -> None:
    cloud = FakeCloud(status=429)
    sink = CloudSink("k", transport=cloud.transport())
    await sink(event())
    await sink.aclose()
    assert sink._worker is None and not sink._queue
