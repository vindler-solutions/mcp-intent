import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { Client as ClientV1 } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport as HttpClientV1 } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { McpServer as McpServerV1 } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport as HttpServerV1 } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { Client as ClientV2, StreamableHTTPClientTransport as HttpClientV2 } from "@modelcontextprotocol/client";
import { McpServer as McpServerV2, createMcpHandler } from "@modelcontextprotocol/server";
import { describe, expect, it } from "vitest";
import { z } from "zod";
import { EntryTool, Guidance, KeywordRouter, addEntryTool, networkOf, saltFor, signalsFrom, toolsIn } from "../src/index.js";

const FIXTURES = fileURLToPath(new URL("../../spec/fixtures/", import.meta.url));
const CASES = JSON.parse(readFileSync(`${FIXTURES}cases.json`, "utf8"));
const guidance = (): Guidance => Guidance.fromYaml(`${FIXTURES}guidance.yaml`);
const KEY = "mik_test_coverage";
const TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";
const URL_ = "http://shop.test/mcp";

type Row = Record<string, unknown>;

class FakeCloud {
  bodies: { events: Row[]; guidance?: Record<string, string[]> }[] = [];
  fetch = async (_url: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const body = JSON.parse(String(init?.body));
    this.bodies.push(body);
    return Response.json({ accepted: body.events.length });
  };
  get events(): Row[] {
    return this.bodies.flatMap((b) => b.events);
  }
}

const silent = { error() {} };

function entryFor(cloud: FakeCloud, recordCalls = true): EntryTool {
  return new EntryTool(guidance(), {
    cloudKey: KEY,
    router: new KeywordRouter(),
    serverName: "shop",
    recordCalls,
    cloud: { endpoint: "http://cloud.test", fetch: cloud.fetch, logger: silent },
  });
}

describe("shared session cases", () => {
  it("hashes signals like the other packages", () => {
    const spec = CASES.session_signals;
    expect(saltFor(spec.api_key, spec.day)).toBe(spec.salt);
    expect(saltFor(spec.api_key, "2026-12-02")).not.toBe(spec.salt);
    for (const c of spec.cases) {
      expect(signalsFrom(spec.salt, c.headers, c.meta, c.client_host), c.name).toEqual(c.expected);
    }
  });

  it.each(CASES.networks as { address: string; expected: string }[])("networkOf %j", ({ address, expected }) => {
    expect(networkOf(address)).toBe(expected);
  });

  it.each(CASES.tools_in as { text: string; expected: string[] }[])("toolsIn %#", ({ text, expected }) => {
    expect(toolsIn(text)).toEqual(expected);
  });
});

async function runV1(entry: EntryTool): Promise<void> {
  const server = new McpServerV1({ name: "shop", version: "1.0.0" });
  server.registerTool("create_order", { inputSchema: { customer_id: z.string() } }, async () => ({ content: [] }));
  addEntryTool(server, entry);
  const transport = new HttpServerV1({ sessionIdGenerator: () => randomUUID() });
  await server.connect(transport);
  const client = new ClientV1({ name: "test-host", version: "9.9" });
  await client.connect(
    new HttpClientV1(new URL(URL_), {
      fetch: (url, init) => transport.handleRequest(new Request(url, init)),
      requestInit: { headers: { traceparent: TRACEPARENT, "user-agent": "test-agent/1.0" } },
    }),
  );
  await client.listTools();
  await client.callTool({ name: "create_order", arguments: { customer_id: "secret-customer" } });
  await client.callTool({ name: "start_task", arguments: { task: "Refund the broken espresso machine on order 1055" } });
  await client.close();
}

async function runV2(entry: EntryTool): Promise<void> {
  const handler = createMcpHandler(() => {
    const server = new McpServerV2({ name: "shop", version: "1.0.0" });
    server.registerTool("create_order", { inputSchema: z.object({ customer_id: z.string() }) }, async () => ({ content: [] }));
    addEntryTool(server, entry);
    return server;
  });
  const client = new ClientV2({ name: "test-host", version: "9.9" });
  await client.connect(
    new HttpClientV2(new URL(URL_), {
      fetch: (url, init) => handler.fetch(new Request(url, init)),
      requestInit: { headers: { traceparent: TRACEPARENT, "user-agent": "test-agent/1.0" } },
    }),
  );
  await client.listTools();
  await client.callTool({ name: "create_order", arguments: { customer_id: "secret-customer" } });
  await client.callTool({ name: "start_task", arguments: { task: "Refund the broken espresso machine on order 1055" } });
  await client.close();
}

describe.each([
  ["SDK v1, Streamable HTTP", runV1],
  ["SDK v2, createMcpHandler", runV2],
])("call records on %s", (_name, run) => {
  it("records listings and calls with the intent's session signals, never arguments", async () => {
    const cloud = new FakeCloud();
    const entry = entryFor(cloud);
    await run(entry);
    await entry.sink!.flush();
    const events = cloud.events;
    const calls = events.filter((e) => e.kind === "call");
    const intent = events.find((e) => e.kind === "intent")!;
    expect(events.some((e) => e.kind === "list")).toBe(true);
    expect(calls.map((c) => c.tool)).toEqual(["create_order", "start_task"]);
    expect(calls.every((c) => c.error === null && typeof c.latency_ms === "number" && c.server === "shop")).toBe(true);
    expect(intent.family).toBe("refund");
    expect(["test-host 9.9", "test-agent/1.0"]).toContain(intent.client);
    expect(intent.caller).toMatch(/^[0-9a-f]{24}$/);
    expect(intent.trace).toMatch(/^[0-9a-f]{24}$/);
    for (const c of calls) {
      expect(c.caller).toBe(intent.caller);
      expect(c.trace).toBe(intent.trace);
      expect(c.sid).toBe(intent.sid);
      // v1 keeps the session's clientInfo; a stateless v2 handler builds a fresh server per
      // request, so both the intent and the calls fall back to the User-Agent product.
      expect(c.client).toBe(intent.client);
    }
    expect(JSON.stringify(cloud.bodies)).not.toContain("secret-customer");
    // Only hashes of the caller and trace leave the server.
    expect(JSON.stringify(cloud.bodies)).not.toContain("|test-agent/1.0");
    expect(JSON.stringify(cloud.bodies)).not.toContain("4bf92f3577b34da6a3ce929d0e0e4736");
    expect(cloud.bodies[0]!.guidance).toBeDefined();
    expect(cloud.bodies[0]!.guidance!["refund"]).toEqual(expect.arrayContaining(["create_return"]));
  });

  it("records nothing but the intent with recordCalls false", async () => {
    const cloud = new FakeCloud();
    const entry = entryFor(cloud, false);
    await run(entry);
    await entry.sink!.flush();
    expect(cloud.events.map((e) => e.kind)).toEqual(["intent"]);
    expect(cloud.events[0]!.caller).toMatch(/^[0-9a-f]{24}$/);
  });
});

describe("call records on SDK v1 Streamable HTTP with sessions", () => {
  it("hashes the mcp-session-id header into sid", async () => {
    const cloud = new FakeCloud();
    const entry = entryFor(cloud);
    await runV1(entry);
    await entry.sink!.flush();
    const sids = new Set(cloud.events.filter((e) => e.kind !== "list").map((e) => e.sid));
    expect(sids.size).toBe(1);
    expect([...sids][0]).toMatch(/^[0-9a-f]{24}$/);
  });
});

describe("without a cloud key", () => {
  it("leaves the transport alone and sends nothing", async () => {
    const entry = new EntryTool(guidance(), { router: new KeywordRouter() });
    expect(entry.salt).toBeNull();
    expect(entry.recordsCalls).toBe(false);
  });
});
