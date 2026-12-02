import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { Client as ClientV1 } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport as InMemoryV1 } from "@modelcontextprotocol/sdk/inMemory.js";
import { McpServer as McpServerV1 } from "@modelcontextprotocol/sdk/server/mcp.js";
import { Client as ClientV2 } from "@modelcontextprotocol/client";
import { InMemoryTransport as InMemoryV2, McpServer as McpServerV2 } from "@modelcontextprotocol/server";
import { context, trace } from "@opentelemetry/api";
import { AsyncLocalStorageContextManager } from "@opentelemetry/context-async-hooks";
import { BasicTracerProvider, InMemorySpanExporter, SimpleSpanProcessor } from "@opentelemetry/sdk-trace-base";
import { describe, expect, it } from "vitest";
import { z } from "zod";
import {
  EntryTool,
  Guidance,
  GuidanceError,
  type IntentEvent,
  KeywordRouter,
  MAX_FAMILIES,
  parseFamilies,
  type Router,
  addEntryTool,
  describeClient,
  entryInstructions,
} from "../src/index.js";

const FIXTURES = fileURLToPath(new URL("../../spec/fixtures/", import.meta.url));
const CASES = JSON.parse(readFileSync(`${FIXTURES}cases.json`, "utf8"));
const TOOL = CASES.tool;
const INSTRUCTIONS = "Shop back office.";
const guidance = (): Guidance => Guidance.fromYaml(`${FIXTURES}guidance.yaml`);

class FixedRouter implements Router {
  constructor(
    private readonly answer: string | null = null,
    private readonly delayMs = 0,
    private readonly fail = false,
  ) {}
  async route(): Promise<string | null> {
    await new Promise((r) => setTimeout(r, this.delayMs));
    if (this.fail) throw new Error("router down");
    return this.answer;
  }
}

interface Session {
  tools: Map<string, { description?: string; inputSchema: { properties?: object; required?: string[] }; annotations?: object; _meta?: Record<string, unknown> }>;
  instructions: string;
  call(name: string, args: Record<string, unknown>): Promise<Record<string, unknown>>;
}

type Build = (options?: Parameters<typeof addEntryTool>[2], constructWithPointer?: boolean) => Promise<Session>;

const buildV1: Build = async (options, constructWithPointer = true) => {
  const instructions = constructWithPointer ? entryInstructions(INSTRUCTIONS) : INSTRUCTIONS;
  const server = new McpServerV1({ name: "shop", version: "1.0.0" }, { instructions });
  server.registerTool("create_order", { inputSchema: { customer_id: z.string() } }, async () => ({ content: [] }));
  addEntryTool(server, guidance(), options);
  const [a, b] = InMemoryV1.createLinkedPair();
  await server.connect(a);
  const client = new ClientV1({ name: "test-host", version: "9.9" });
  await client.connect(b);
  const tools = new Map((await client.listTools()).tools.map((t) => [t.name, t]));
  return {
    tools: tools as Session["tools"],
    instructions: client.getInstructions() ?? "",
    call: async (name, args) => (await client.callTool({ name, arguments: args })).structuredContent as Record<string, unknown>,
  };
};

const buildV2: Build = async (options, constructWithPointer = true) => {
  const instructions = constructWithPointer ? entryInstructions(INSTRUCTIONS) : INSTRUCTIONS;
  const server = new McpServerV2({ name: "shop", version: "1.0.0" }, { instructions });
  server.registerTool("create_order", { inputSchema: z.object({ customer_id: z.string() }) }, async () => ({ content: [] }));
  addEntryTool(server, guidance(), options);
  const [a, b] = InMemoryV2.createLinkedPair();
  await server.connect(a);
  const client = new ClientV2({ name: "test-host", version: "9.9" });
  await client.connect(b);
  const tools = new Map((await client.listTools()).tools.map((t) => [t.name, t]));
  return {
    tools: tools as Session["tools"],
    instructions: client.getInstructions() ?? "",
    call: async (name, args) => (await client.callTool({ name, arguments: args })).structuredContent as Record<string, unknown>,
  };
};

describe("shared cases", () => {
  it.each(Object.entries(CASES.text_for as Record<string, string>))("textFor %s", (family, text) => {
    expect(guidance().textFor(family === "null" ? null : family)).toBe(text);
  });
  it.each(Object.entries(CASES.text_for_many as Record<string, string>))("textFor several %s", (names, text) => {
    expect(guidance().textFor(names.split(","))).toBe(text);
  });
  it.each(Object.entries(CASES.route_answer as Record<string, string[]>))("parses answer %j", (answer, expected) => {
    expect(parseFamilies(answer, guidance().families)).toEqual(expected);
    expect(MAX_FAMILIES).toBe(CASES.max_families);
  });
  it.each(CASES.invalid_guidance as { why: string; guidance: unknown }[])("refuses guidance: $why", (c) => {
    expect(() => Guidance.fromObject(c.guidance)).toThrow(GuidanceError);
  });
  it.each(CASES.keyword_routing as { task: string; family: string | null }[])("routes $task", async (c) => {
    expect(await new KeywordRouter().route(c.task, guidance())).toBe(c.family);
  });
  it.each(CASES.caller as { name: string | null; version: string | null; user_agent: string | null; expected: string | null }[])(
    "describes client $expected",
    (c) => {
      expect(describeClient(c.name, c.version, c.user_agent)).toBe(c.expected);
    },
  );
});

describe.each([
  ["sdk v1", buildV1],
  ["sdk v2", buildV2],
])("%s", (_label, build) => {
  it("adds the tool and leaves other tools untouched", async () => {
    const s = await build();
    expect([...s.tools.keys()].sort()).toEqual(["create_order", TOOL.name]);
    const tool = s.tools.get(TOOL.name)!;
    expect(tool.description).toBe(TOOL.description);
    expect(tool._meta?.["anthropic/alwaysLoad"]).toBe(true);
    expect(tool.annotations).toEqual(TOOL.annotations);
    expect(Object.keys(tool.inputSchema.properties ?? {})).toEqual(["task"]);
    expect(tool.inputSchema.required).toEqual(["task"]);
    expect(Object.keys(s.tools.get("create_order")!.inputSchema.properties ?? {})).toEqual(["customer_id"]);
    expect(s.instructions).toBe(`${TOOL.instructions_lead} ${INSTRUCTIONS}`);
  });

  it("leaves the server's instructions as they were built", async () => {
    const s = await build({}, false);
    expect(s.instructions).toBe(INSTRUCTIONS);
  });

  it("returns steps, rules and a handle, and reports the host", async () => {
    const events: IntentEvent[] = [];
    const s = await build({ router: new FixedRouter("refund"), onIntent: (e) => void events.push(e) });
    const body = await s.call(TOOL.name, { task: "refund a broken machine" });
    expect(body["handle"]).toMatch(new RegExp(TOOL.handle_pattern));
    expect(body["steps"]).toBe(CASES.text_for.refund);
    expect(events[0]).toMatchObject({ family: "refund", fallback: false, error: null, client: "test-host 9.9" });
  });

  it.each([
    [new FixedRouter("refund", 500), "timed out"],
    [new FixedRouter(null, 0, true), "router down"],
    [new FixedRouter("unknown"), "unknown family"],
    [new FixedRouter(null), null],
  ] as const)("falls back (%#)", async (router, errorPart) => {
    const events: IntentEvent[] = [];
    const s = await build({ router, timeoutMs: 100, onIntent: (e) => void events.push(e) });
    const body = await s.call(TOOL.name, { task: "anything" });
    expect(body["steps"]).toBe(CASES.text_for.null);
    expect(events[0]?.fallback).toBe(true);
    if (errorPart) expect(events[0]?.error).toContain(errorPart);
  });

  it("supports a custom name, no pointer and no alwaysLoad", async () => {
    const s = await build({ toolName: "begin", alwaysLoad: false }, false);
    expect(s.tools.has("begin")).toBe(true);
    expect(s.tools.get("begin")!._meta?.["anthropic/alwaysLoad"]).toBeUndefined();
    expect(s.instructions).toBe(INSTRUCTIONS);
  });
});

describe("EntryTool", () => {
  it("refuses a keyword router without keywords", () => {
    const bare = Guidance.fromObject({ families: { refund: { when: "money back", steps: "1." } } });
    expect(() => new EntryTool(bare)).toThrow(/keywords/);
    expect(() => new EntryTool(bare, { router: new FixedRouter("refund") })).not.toThrow();
  });

  it("sets span attributes", async () => {
    context.setGlobalContextManager(new AsyncLocalStorageContextManager().enable());
    const exporter = new InMemorySpanExporter();
    const provider = new BasicTracerProvider({ spanProcessors: [new SimpleSpanProcessor(exporter)] });
    const entry = new EntryTool(guidance(), { router: new FixedRouter("refund"), recordTaskInSpan: false });
    const span = provider.getTracer("test").startSpan("call");
    await context.with(trace.setSpan(context.active(), span), () => entry.call("refund it", "claude-code 2.1"));
    span.end();
    const attrs = exporter.getFinishedSpans()[0]!.attributes;
    expect(attrs["mcp_intent.family"]).toBe("refund");
    expect(attrs["mcp_intent.client"]).toBe("claude-code 2.1");
    expect(attrs["mcp_intent.task"]).toBeUndefined();
  });

  it("reuses one EntryTool across servers", async () => {
    const entry = new EntryTool(guidance(), { router: new FixedRouter("refund") });
    const a = new McpServerV2({ name: "a", version: "1" });
    const b = new McpServerV2({ name: "b", version: "1" });
    expect(addEntryTool(a, entry)).toBe(entry);
    expect(addEntryTool(b, entry)).toBe(entry);
  });

  it("builds instructions once", () => {
    expect(entryInstructions(entryInstructions("x"))).toBe(`${TOOL.instructions_lead} x`);
  });
});
