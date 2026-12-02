from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from conftest import CASES, INSTRUCTIONS, build_fastmcp, fixture_guidance
from fastmcp import FastMCP
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from mcp_intent import (
    EntryTool,
    Guidance,
    GuidanceError,
    IntentEvent,
    KeywordRouter,
    add_entry_tool,
    entry_instructions,
)
from mcp_intent.core import describe_client
from mcp_intent.routers import MAX_FAMILIES, parse_families

TOOL = CASES["tool"]


class FixedRouter:
    def __init__(self, answer: str | None = None, delay: float = 0.0, fail: bool = False) -> None:
        self.answer, self.delay, self.fail = answer, delay, fail

    async def route(self, task: str, guidance: Guidance) -> str | None:
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("router down")
        return self.answer


@pytest.mark.parametrize("family", list(CASES["text_for"]))
def test_text_for_matches_shared_cases(family: str) -> None:
    key = None if family == "null" else family
    assert fixture_guidance().text_for(key) == CASES["text_for"][family]


@pytest.mark.parametrize("case", CASES["invalid_guidance"], ids=lambda c: c["why"])
def test_invalid_guidance_is_refused(case: dict[str, Any]) -> None:
    with pytest.raises(GuidanceError):
        Guidance.from_mapping(case["guidance"])


@pytest.mark.parametrize("case", CASES["keyword_routing"], ids=lambda c: c["task"][:30])
async def test_keyword_router_matches_shared_cases(case: dict[str, Any]) -> None:
    assert await KeywordRouter().route(case["task"], fixture_guidance()) == case["family"]


@pytest.mark.parametrize("case", CASES["caller"], ids=lambda c: str(c["expected"]))
def test_describe_client(case: dict[str, Any]) -> None:
    assert describe_client(case["name"], case["version"], case["user_agent"]) == case["expected"]


async def test_tool_is_added_and_other_tools_untouched(framework: Any) -> None:
    build, session = framework
    mcp, _ = build()
    async with session(mcp) as s:
        assert set(s.tools) == {"create_order", TOOL["name"]}
        tool = s.tools[TOOL["name"]]
        assert tool.description == TOOL["description"]
        assert (tool.meta or {}).get("anthropic/alwaysLoad") is True
        dumped = tool.annotations.model_dump(by_alias=True, exclude_none=True)
        assert dumped == TOOL["annotations"]
        assert list(tool.input_schema["properties"]) == ["task"]
        assert tool.input_schema["required"] == ["task"]
        assert set(s.tools["create_order"].input_schema["properties"]) == {"customer_id"}
        assert s.instructions == f"{TOOL['instructions_lead']} {INSTRUCTIONS}"


async def test_call_returns_steps_rules_and_handle(framework: Any) -> None:
    build, session = framework
    events: list[IntentEvent] = []
    mcp, _ = build(router=FixedRouter("refund"), on_intent=events.append)
    async with session(mcp) as s:
        body = await s.call(TOOL["name"], {"task": "refund a broken machine"})
    assert re.match(TOOL["handle_pattern"], body["handle"])
    assert body["steps"] == CASES["text_for"]["refund"]
    assert events[0].family == "refund" and not events[0].fallback and events[0].error is None
    assert events[0].client  # every in-process client sends clientInfo


@pytest.mark.parametrize(
    ("router", "error_part"),
    [
        (FixedRouter("refund", delay=0.5), "timed out"),
        (FixedRouter(fail=True), "router down"),
        (FixedRouter("unknown"), "unknown family"),
        (FixedRouter(None), None),
    ],
)
async def test_router_problems_fall_back(
    framework: Any, router: FixedRouter, error_part: str | None
) -> None:
    build, session = framework
    events: list[IntentEvent] = []
    mcp, _ = build(router=router, timeout=0.1, on_intent=events.append)
    async with session(mcp) as s:
        body = await s.call(TOOL["name"], {"task": "anything"})
    assert body["steps"] == CASES["text_for"]["null"]
    assert events[0].fallback
    if error_part:
        assert error_part in (events[0].error or "")


async def test_custom_tool_name_and_no_pointer(framework: Any) -> None:
    build, session = framework
    mcp, _ = build(tool_name="begin", point_instructions=False, always_load=False)
    async with session(mcp) as s:
        assert "begin" in s.tools and not (s.tools["begin"].meta or {}).get("anthropic/alwaysLoad")
        assert s.instructions == INSTRUCTIONS


def test_keyword_router_requires_keywords() -> None:
    bare = Guidance.from_mapping({"families": {"refund": {"when": "money back", "steps": "1."}}})
    with pytest.raises(GuidanceError, match="keywords"):
        add_entry_tool(FastMCP("x"), bare)
    add_entry_tool(FastMCP("y"), bare, router=FixedRouter("refund"))


def test_instructions_pointer_is_not_doubled() -> None:
    mcp, _ = build_fastmcp()
    add_entry_tool(mcp, fixture_guidance(), tool_name="start_task")
    assert (mcp.instructions or "").count("Start by calling start_task") == 1
    assert entry_instructions(entry_instructions("x")) == f"{TOOL['instructions_lead']} x"


def test_unsupported_server_is_refused() -> None:
    with pytest.raises(TypeError, match="EntryTool"):
        add_entry_tool(object(), fixture_guidance())


async def test_entry_tool_works_without_a_framework() -> None:
    entry = EntryTool(fixture_guidance(), router=FixedRouter("new_order"))
    body = await entry.call("order for Pinecrest", client="custom 1.0")
    assert body["steps"] == CASES["text_for"]["new_order"]


async def test_async_hook_is_awaited() -> None:
    seen: list[str] = []

    async def hook(event: IntentEvent) -> None:
        seen.append(event.task)

    entry = EntryTool(fixture_guidance(), router=FixedRouter("refund"), on_intent=hook)
    await entry.call("refund it")
    assert seen == ["refund it"]


async def test_span_attributes() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    entry = EntryTool(fixture_guidance(), router=FixedRouter("refund"), record_task_in_span=False)
    with provider.get_tracer("test").start_as_current_span("call"):
        await entry.call("refund it", client="claude-code 2.1")
    attrs = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attrs["mcp_intent.family"] == "refund"
    assert attrs["mcp_intent.client"] == "claude-code 2.1"
    assert "mcp_intent.task" not in attrs


def test_subclassed_servers_are_recognised() -> None:
    from mcp.server.mcpserver import MCPServer

    class MyFastMCP(FastMCP):
        pass

    class MyServer(MCPServer):  # type: ignore[type-arg]
        pass

    assert add_entry_tool(MyFastMCP("a"), fixture_guidance()).tool_name == TOOL["name"]
    server = MyServer("b", instructions=entry_instructions())
    assert add_entry_tool(server, fixture_guidance()).tool_name == TOOL["name"]


def test_mcpserver_without_pointer_is_refused() -> None:
    from mcp.server.mcpserver import MCPServer

    with pytest.raises(ValueError, match="entry_instructions"):
        add_entry_tool(MCPServer("x", instructions="Shop."), fixture_guidance())
    add_entry_tool(MCPServer("y"), fixture_guidance(), point_instructions=False)


@pytest.mark.parametrize("names", list(CASES["text_for_many"]))
def test_text_for_several_families_matches_shared_cases(names: str) -> None:
    assert fixture_guidance().text_for(names.split(",")) == CASES["text_for_many"][names]


@pytest.mark.parametrize("answer", list(CASES["route_answer"]))
def test_route_answer_parsing_matches_shared_cases(answer: str) -> None:
    names = fixture_guidance().families
    assert parse_families(answer, names) == CASES["route_answer"][answer]
    assert MAX_FAMILIES == CASES["max_families"]


class ListRouter:
    def __init__(self, answer: list[str]) -> None:
        self.answer = answer

    async def route(self, task: str, guidance: Guidance) -> list[str]:
        return self.answer


async def test_several_families_are_answered_and_recorded() -> None:
    events: list[IntentEvent] = []
    entry = EntryTool(fixture_guidance(), router=ListRouter(["refund", "address_change"]),
                      on_intent=events.append)  # fmt: skip
    body = await entry.call("refund order 7 and change the address")
    assert body["steps"] == CASES["text_for_many"]["refund,address_change"]
    assert events[0].family == "refund"
    assert events[0].families == ("refund", "address_change")
    assert events[0].fallback is False


async def test_unknown_families_are_dropped_and_reported() -> None:
    events: list[IntentEvent] = []
    entry = EntryTool(fixture_guidance(), router=ListRouter(["ghost", "refund"]),
                      on_intent=events.append)  # fmt: skip
    await entry.call("refund it")
    assert events[0].families == ("refund",) and "ghost" in (events[0].error or "")
