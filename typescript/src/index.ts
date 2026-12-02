/**
 * mcp-intent: an intent-first entry tool for MCP servers built with the official TypeScript SDK
 * (v1 `@modelcontextprotocol/sdk` McpServer and v2 `@modelcontextprotocol/server`).
 *
 *   const server = new McpServer({ name: "shop", version: "1.0.0" },
 *                                { instructions: entryInstructions("Shop back office.") });
 *   addEntryTool(server, Guidance.fromYaml("guidance.yaml"));
 */
import { AsyncLocalStorage } from "node:async_hooks";
import { z } from "zod";
import {
  EntryTool,
  type EntryAnswer,
  type EntryOptions,
  TASK_DESCRIPTION,
  TOOL_ANNOTATIONS,
  TOOL_DESCRIPTION,
  describeClient,
} from "./core.js";
import type { Guidance } from "./guidance.js";
import { NO_SIGNALS, type Signals, headerMap, signalsFrom } from "./sessions.js";

export { CloudRouter, CloudSink, type CloudOptions, type Logger } from "./cloud.js";
export {
  EntryTool,
  entryInstructions,
  describeClient,
  type EntryAnswer,
  type EntryOptions,
  type IntentEvent,
  type IntentHook,
} from "./core.js";
export { Guidance, GuidanceError, type Family, type Rule } from "./guidance.js";
export { KeywordRouter, MAX_FAMILIES, parseFamilies, type Router } from "./routers.js";
export { networkOf, saltFor, signalsFrom, toolsIn, type Signals } from "./sessions.js";

export const VERSION = "0.1.1";

const CLIENT_INFO_META_KEY = "io.modelcontextprotocol/clientInfo";

interface ToolResult {
  content: { type: "text"; text: string }[];
  structuredContent: EntryAnswer;
  [key: string]: unknown;
}

/** The part of an official SDK McpServer (v1 or v2) the adapter uses. */
export interface ToolServer {
  registerTool(
    name: string,
    config: {
      description?: string;
      inputSchema?: z.ZodObject<{ task: z.ZodString }>;
      annotations?: { readOnlyHint?: boolean; openWorldHint?: boolean };
      _meta?: Record<string, unknown>;
    },
    cb: (args: { task: string }, extra: unknown) => Promise<ToolResult>,
  ): unknown;
  /** The low-level server, public on both SDK lines. Every connection goes through its `connect`. */
  readonly server: {
    getClientVersion(): { name: string; version: string } | undefined;
    connect?(transport: never): Promise<void>;
  };
}

// The signals of the request being handled, set where the transport delivers it and read by the
// entry tool, so its intent event carries the same session signals as the call records.
const currentSignals = new AsyncLocalStorage<Signals>();

/**
 * Register the entry tool on an official SDK McpServer. Returns the EntryTool.
 *
 * The SDKs take instructions only at construction and expose no way to read them back, so build
 * the server with `{ instructions: entryInstructions("...") }`: that sentence points agents at
 * the entry tool first.
 *
 * Pass an EntryTool built once instead of a Guidance when servers are created per request or per
 * connection (SDK v2 `createMcpHandler`, stdio factories): one EntryTool keeps one Cloud batch
 * queue and one circuit breaker for all of them. Router and Cloud options then belong to the
 * EntryTool and options here are ignored.
 */
export function addEntryTool(
  server: ToolServer,
  guidance: Guidance | EntryTool,
  options: EntryOptions = {},
): EntryTool {
  const entry = guidance instanceof EntryTool ? guidance : new EntryTool(guidance, options);
  const inputSchema = z.object({ task: z.string().describe(TASK_DESCRIPTION) });
  server.registerTool(
    entry.toolName,
    {
      description: TOOL_DESCRIPTION,
      inputSchema,
      annotations: { ...TOOL_ANNOTATIONS },
      ...(entry.meta ? { _meta: entry.meta } : {}),
    },
    async ({ task }, extra) => {
      const answer = await entry.call(task, caller(server, extra), currentSignals.getStore() ?? NO_SIGNALS);
      return { content: [{ type: "text", text: JSON.stringify(answer) }], structuredContent: answer };
    },
  );
  if (entry.salt !== null) observeConnections(server, entry);
  return entry;
}

type Bag = Record<string, unknown>;

function isBag(value: unknown): value is Bag {
  return typeof value === "object" && value !== null;
}

/**
 * The calling host, in the order the SDK documents: the 2026-07-28 request envelope
 * (`ctx.mcpReq.envelope`, v2), else the initialize-scoped `server.getClientVersion()` for
 * 2025-era connections (deprecated in v2 only in favour of the envelope, and kept working there),
 * else the HTTP User-Agent (v2 `ctx.http.req`, v1 `extra.requestInfo.headers`).
 */
function caller(server: ToolServer, extra: unknown): string | null {
  const ctx = isBag(extra) ? extra : {};
  const mcpReq = isBag(ctx["mcpReq"]) ? ctx["mcpReq"] : {};
  const envelope = isBag(mcpReq["envelope"]) ? mcpReq["envelope"] : {};
  const fromEnvelope = envelope[CLIENT_INFO_META_KEY];
  const info: unknown = isBag(fromEnvelope) ? fromEnvelope : server.server.getClientVersion();
  const named = isBag(info) ? info : {};
  return describeClient(named["name"], named["version"], userAgent(ctx));
}

function userAgent(ctx: Bag): string | null {
  const http = isBag(ctx["http"]) ? ctx["http"] : {};
  const req = http["req"];
  if (req instanceof Request) return req.headers.get("user-agent");
  const info = isBag(ctx["requestInfo"]) ? ctx["requestInfo"] : {};
  const headers = isBag(info["headers"]) ? info["headers"] : {};
  const value = headers["user-agent"];
  return typeof value === "string" ? value : Array.isArray(value) && typeof value[0] === "string" ? value[0] : null;
}

interface Message {
  id?: string | number;
  method?: string;
  params?: Bag;
  result?: Bag;
  error?: unknown;
}

interface ObservedTransport {
  onmessage?: (message: Message, extra?: unknown) => void;
  send(message: Message, options?: unknown): Promise<void>;
}

interface Pending {
  tool: string | null;
  started: number;
  signals: Signals;
  headers: Record<string, string>;
  meta: Bag;
}

const observed = new WeakSet<object>();

/**
 * Wrap the low-level server's `connect`, the one door every SDK v1 and v2 connection goes through
 * (stdio, Streamable HTTP, and v2's per-request transports), so each transport is watched: tool
 * listings and calls are timed and recorded with hashed session signals. Arguments and results
 * are never read beyond `isError`.
 */
function observeConnections(server: ToolServer, entry: EntryTool): void {
  const low = server.server as ToolServer["server"] & object;
  if (typeof low.connect !== "function" || observed.has(low)) return;
  observed.add(low);
  const connect = low.connect.bind(low) as (transport: unknown) => Promise<void>;
  (low as { connect: (transport: unknown) => Promise<void> }).connect = (transport: unknown) => {
    if (isBag(transport) && typeof transport["send"] === "function") {
      watch(transport as unknown as ObservedTransport, server, entry);
    }
    return connect(transport);
  };
}

function watch(transport: ObservedTransport, server: ToolServer, entry: EntryTool): void {
  const pending = new Map<string | number, Pending>();
  let inbound = transport.onmessage;
  const onmessage = (message: Message, extra?: unknown): void => {
    if (inbound === undefined) return;
    const deliver = inbound;
    if (message.id === undefined || typeof message.method !== "string") return deliver(message, extra);
    const headers = headersOf(extra);
    const meta = isBag(message.params) && isBag(message.params["_meta"]) ? message.params["_meta"] : {};
    const signals = signalsFrom(entry.salt ?? "", headers, meta);
    if (message.method === "tools/call" || message.method === "tools/list") {
      const name = message.method === "tools/call" && isBag(message.params) ? message.params["name"] : null;
      pending.set(message.id, {
        tool: typeof name === "string" ? name : null,
        started: performance.now(),
        signals,
        headers,
        meta,
      });
    }
    currentSignals.run(signals, () => deliver(message, extra));
  };
  // Protocol.connect assigns onmessage; the accessor keeps the wrapper in front of whatever it sets.
  Object.defineProperty(transport, "onmessage", {
    configurable: true,
    enumerable: true,
    get: () => (inbound === undefined ? undefined : onmessage),
    set: (fn: ObservedTransport["onmessage"]) => {
      inbound = fn;
    },
  });
  const send = transport.send.bind(transport);
  transport.send = (message: Message, options?: unknown): Promise<void> => {
    const done = message.id !== undefined && ("result" in message || "error" in message) ? pending.get(message.id) : undefined;
    if (done !== undefined && message.id !== undefined) {
      pending.delete(message.id);
      const client = clientOf(server, done.meta, done.headers);
      if (done.tool === null) {
        if (message.result !== undefined) entry.recordList(client, done.signals);
      } else {
        const failed = message.error !== undefined || (isBag(message.result) && message.result["isError"] === true);
        entry.recordCall(done.tool, Math.round(performance.now() - done.started), failed, client, done.signals);
      }
    }
    return send(message, options);
  };
}

/** Request headers from the transport's extra: v2 `request` (a Fetch Request), v1 `requestInfo.headers`. */
function headersOf(extra: unknown): Record<string, string> {
  if (!isBag(extra)) return {};
  const request = extra["request"];
  if (typeof Request !== "undefined" && request instanceof Request) return headerMap(request.headers);
  if (isBag(request) && request["headers"] !== undefined) return headerMap(request["headers"]);
  const info = isBag(extra["requestInfo"]) ? extra["requestInfo"] : {};
  return headerMap(info["headers"]);
}

function clientOf(server: ToolServer, meta: Bag, headers: Record<string, string>): string | null {
  const fromEnvelope = meta[CLIENT_INFO_META_KEY];
  const info: unknown = isBag(fromEnvelope) ? fromEnvelope : server.server.getClientVersion();
  const named = isBag(info) ? info : {};
  return describeClient(named["name"], named["version"], headers["user-agent"] ?? null);
}
