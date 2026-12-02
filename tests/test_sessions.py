from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx2 as httpx
import pytest
from fastmcp import Client, FastMCP

from mcp_intent import Guidance, add_entry_tool
from mcp_intent.sessions import EMPTY, network_of, salt_for, signals_from, tools_in

SALT = salt_for("mi_live_test")
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
GUIDANCE = Guidance.from_mapping(
    {
        "families": {
            "refund": {
                "when": "a customer wants money back",
                "keywords": ["refund"],
                "steps": "1. get_order\n2. create_return, then approve_refund.",
            },
            "new_order": {
                "when": "placing an order",
                "keywords": ["order for"],
                "steps": "1. create_order from the right warehouse.",
            },
        }
    }
)


def test_exact_session_id_from_header_or_chatgpt_meta() -> None:
    from_header = signals_from(SALT, {"mcp-session-id": "abc"})
    from_meta = signals_from(SALT, {}, {"openai/session": "abc"})
    assert from_header["sid"] == from_meta["sid"] is not None
    assert "abc" not in json.dumps(from_header)


def test_trace_id_is_read_from_traceparent_only_when_well_formed() -> None:
    assert signals_from(SALT, {"traceparent": TRACEPARENT})["trace"] is not None
    assert signals_from(SALT, {"traceparent": "garbage"})["trace"] is None


def test_caller_prefers_authorization_then_ip_and_agent() -> None:
    with_auth = signals_from(
        SALT, {"authorization": "Bearer tok", "user-agent": "ua"}, None, "1.2.3.4"
    )
    other_ip = signals_from(
        SALT, {"authorization": "Bearer tok", "user-agent": "ua"}, None, "5.6.7.8"
    )
    assert with_auth["caller"] == other_ip["caller"]  # same token, same caller
    a = signals_from(SALT, {"user-agent": "ua"}, None, "1.2.3.4")
    b = signals_from(SALT, {"user-agent": "ua"}, None, "5.6.7.8")
    assert a["caller"] != b["caller"]
    forwarded = signals_from(
        SALT, {"x-forwarded-for": "9.9.9.9, 10.0.0.1", "user-agent": "ua"}, None, "10.0.0.1"
    )
    assert (
        forwarded["caller"] == signals_from(SALT, {"user-agent": "ua"}, None, "9.9.9.9")["caller"]
    )
    assert "tok" not in json.dumps(with_auth) and "1.2.3.4" not in json.dumps(a)


def test_salt_changes_every_hash() -> None:
    headers = {"mcp-session-id": "abc", "user-agent": "ua"}
    assert signals_from(SALT, headers) != signals_from(salt_for("mi_live_other"), headers)


def test_no_request_context_gives_no_signals() -> None:
    assert signals_from(SALT, {}) == EMPTY


def test_tools_in_steps() -> None:
    assert tools_in("1. get_order\n2. create_return, then approve_refund.") == [
        "approve_refund",
        "create_return",
        "get_order",
    ]
    assert tools_in("Call forms-public_get_form first.") == ["forms-public_get_form"]


class FakeCloud:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/v1/events":
            self.bodies.append(body)
            return httpx.Response(200, json={"accepted": len(body["events"])})
        return httpx.Response(200, json={"family": "refund"})

    @property
    def events(self) -> list[dict[str, Any]]:
        return [e for b in self.bodies for e in b["events"]]


def server(monkeypatch: pytest.MonkeyPatch, cloud: FakeCloud, **options: Any) -> FastMCP:
    real = httpx.AsyncClient

    def patched(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(cloud.handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    mcp = FastMCP("shop")

    @mcp.tool
    def get_order(order_id: str) -> str:
        return f"order {order_id}"

    add_entry_tool(mcp, GUIDANCE, cloud_key="mi_live_test", **options)
    return mcp


async def wait_for(cloud: FakeCloud, count: int) -> None:
    for _ in range(60):
        if len(cloud.events) >= count:
            return
        await asyncio.sleep(0.1)


async def test_tool_calls_are_recorded_without_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud()
    mcp = server(monkeypatch, cloud)
    async with Client(mcp) as client:
        await client.call_tool("start_task", {"task": "refund order 1033"})
        await client.call_tool("get_order", {"order_id": "SECRET-1033"})
    await wait_for(cloud, 3)
    kinds = [(e.get("kind", "intent"), e.get("tool") or e.get("family")) for e in cloud.events]
    assert ("intent", "refund") in kinds
    assert ("call", "start_task") in kinds and ("call", "get_order") in kinds
    assert "SECRET-1033" not in json.dumps(cloud.bodies)
    call = next(e for e in cloud.events if e.get("tool") == "get_order")
    assert set(call) >= {"ts", "latency_ms", "error", "client", "server", "sid", "trace", "caller"}
    assert call["error"] is None


async def test_guidance_summary_is_sent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud()
    mcp = server(monkeypatch, cloud)
    async with Client(mcp) as client:
        await client.call_tool("get_order", {"order_id": "1"})
        await wait_for(cloud, 1)
        await client.call_tool("get_order", {"order_id": "2"})
        await wait_for(cloud, 2)
    summaries = [b["guidance"] for b in cloud.bodies if "guidance" in b]
    assert summaries == [
        {"refund": ["approve_refund", "create_return", "get_order"], "new_order": ["create_order"]}
    ]


async def test_record_calls_off_sends_intents_only(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud()
    mcp = server(monkeypatch, cloud, record_calls=False)
    async with Client(mcp) as client:
        await client.call_tool("start_task", {"task": "refund order 1033"})
        await client.call_tool("get_order", {"order_id": "1"})
    await wait_for(cloud, 1)
    await asyncio.sleep(0.3)
    assert [e.get("kind", "intent") for e in cloud.events] == ["intent"]


async def test_failed_tool_call_is_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud()
    mcp = server(monkeypatch, cloud)

    @mcp.tool
    def boom() -> str:
        raise ValueError("nope")

    async with Client(mcp) as client:
        await client.call_tool("boom", {}, raise_on_error=False)
    await wait_for(cloud, 1)
    call = next(e for e in cloud.events if e.get("tool") == "boom")
    assert call["error"] == "error"


async def test_listing_tools_is_recorded_as_a_session_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = FakeCloud()
    mcp = server(monkeypatch, cloud)
    async with Client(mcp) as client:
        await client.list_tools()
    await wait_for(cloud, 1)
    assert [e["kind"] for e in cloud.events] == ["list"]
    assert set(cloud.events[0]) >= {"ts", "client", "server", "sid", "trace", "caller"}


def test_signals_match_shared_cases() -> None:
    from conftest import CASES

    spec = CASES["session_signals"]
    assert salt_for(spec["api_key"], spec["day"]) == spec["salt"]
    assert salt_for(spec["api_key"], "2026-12-02") != spec["salt"]  # a new salt every day
    for case in spec["cases"]:
        got = signals_from(spec["salt"], case["headers"], case.get("meta"), case.get("client_host"))
        assert got == case["expected"], case["name"]


def test_tools_in_matches_shared_cases() -> None:
    from conftest import CASES

    for case in CASES["tools_in"]:
        assert tools_in(case["text"]) == case["expected"]


def test_networks_match_shared_cases() -> None:
    from conftest import CASES

    for case in CASES["networks"]:
        assert network_of(case["address"]) == case["expected"], case["address"]
