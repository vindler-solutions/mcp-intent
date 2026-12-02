/**
 * mcp-intent Cloud: send intent events to a hosted dashboard, and route tasks without a model key.
 * Opt-in: nothing here runs without an API key. A Cloud failure is logged and never fails the
 * agent's call. Wire format in docs/spec.md, section 8.
 */
import type { IntentEvent } from "./core.js";
import type { Guidance } from "./guidance.js";
import type { Signals } from "./sessions.js";
import { KeywordRouter, MAX_FAMILIES, type Router } from "./routers.js";

export const API_KEY_ENV = "MCP_INTENT_API_KEY";
export const ENDPOINT_ENV = "MCP_INTENT_ENDPOINT";
const DEFAULT_ENDPOINT = "https://app.mcp-intent.com";
const FLUSH_INTERVAL_MS = 2_000; // how long an event may wait before it is sent
const MAX_BATCH = 200; // events per request; the Cloud accepts up to 500
const MAX_QUEUE = 10_000; // events held while the Cloud is unreachable, then new ones are dropped
const SEND_TIMEOUT_MS = 5_000;
const ROUTE_TIMEOUT_MS = 2_500; // inside the entry tool's own timeout (3 s by default)
// fetch has no separate connect timeout; an unreachable Cloud costs the full ROUTE_TIMEOUT_MS once,
// then the circuit below skips it for a minute.
const CIRCUIT_OPEN_MS = 60_000; // after the Cloud is unreachable or refuses, route locally this long
const CIRCUIT_STATUSES = new Set([401, 403, 429, 503]); // answers that will repeat
const RATE_LIMIT_PAUSE_MS = 600_000; // after a daily-limit answer, hold events this long
const MAX_TASK_CHARS = 1_000;

export type Fetch = typeof globalThis.fetch;

export interface Logger {
  error(message: string): void;
}

export function resolveKey(key?: string | null): string | null {
  return key || process.env[API_KEY_ENV] || null;
}

/** Cut to n code points, like the Python and Go packages (never half a surrogate pair). */
function truncate(text: string, n: number): string {
  const points = Array.from(text);
  return points.length <= n ? text : points.slice(0, n).join("");
}

function resolveEndpoint(endpoint?: string): string {
  return (endpoint || process.env[ENDPOINT_ENV] || DEFAULT_ENDPOINT).replace(/\/+$/, "");
}

export interface CloudOptions {
  apiKey?: string;
  endpoint?: string;
  fetch?: Fetch;
  logger?: Logger;
}

interface WireSignals {
  sid: string | null;
  trace: string | null;
  caller: string | null;
}

interface WireIntent extends WireSignals {
  kind: "intent";
  ts: string;
  server: string | null;
  task: string | null;
  family: string | null;
  families: string[];
  handle: string;
  latency_ms: number;
  fallback: boolean;
  error: string | null;
  client: string | null;
}

interface WireCall extends WireSignals {
  kind: "call";
  ts: string;
  tool: string;
  latency_ms: number;
  error: "error" | null;
  client: string | null;
  server: string | null;
}

interface WireList extends WireSignals {
  kind: "list";
  ts: string;
  client: string | null;
  server: string | null;
}

type WireEvent = WireIntent | WireCall | WireList;

const signalsOf = (s: Signals): WireSignals => ({ sid: s.sid, trace: s.trace, caller: s.caller });

/** Batches intent events and posts them to the Cloud in the background. */
export class CloudSink {
  private readonly key: string;
  private readonly endpoint: string;
  private readonly fetchFn: Fetch;
  private readonly log: Logger;
  private queue: WireEvent[] = [];
  private timer: ReturnType<typeof setTimeout> | null = null;
  private sending: Promise<void> | null = null;
  private readonly serverName: string | null;
  private readonly sendTaskText: boolean;
  private pausedUntil = 0;
  private dropped = 0;
  /** Family name to the tool names in its steps; sent once, with the first accepted batch. */
  guidanceSummary: Record<string, string[]> | null = null;
  private summarySent = false;

  constructor(options: CloudOptions & { serverName?: string | null; sendTaskText?: boolean } = {}) {
    this.serverName = options.serverName ?? null;
    this.sendTaskText = options.sendTaskText ?? true;
    const key = resolveKey(options.apiKey);
    if (!key) throw new Error(`CloudSink needs an API key: pass apiKey or set ${API_KEY_ENV}`);
    this.key = key;
    this.endpoint = resolveEndpoint(options.endpoint);
    this.fetchFn = options.fetch ?? globalThis.fetch;
    this.log = options.logger ?? console;
  }

  record(event: IntentEvent): void {
    this.enqueue({
      kind: "intent",
      ts: new Date().toISOString(),
      server: this.serverName,
      task: this.sendTaskText ? truncate(event.task, MAX_TASK_CHARS) : null,
      family: event.family,
      families: event.families,
      handle: event.handle,
      latency_ms: event.latencyMs,
      fallback: event.fallback,
      error: event.error,
      client: event.client,
      ...signalsOf(event),
    });
  }

  /** Queue one tool-call record: name, timing, host and hashed session signals. */
  recordCall(tool: string, latencyMs: number, error: boolean, client: string | null, signals: Signals): void {
    this.enqueue({
      kind: "call",
      ts: new Date().toISOString(),
      tool,
      latency_ms: latencyMs,
      error: error ? "error" : null,
      client,
      server: this.serverName,
      ...signalsOf(signals),
    });
  }

  /** Queue a marker that the host listed tools: hosts do it when a conversation starts. */
  recordList(client: string | null, signals: Signals): void {
    this.enqueue({ kind: "list", ts: new Date().toISOString(), client, server: this.serverName, ...signalsOf(signals) });
  }

  private enqueue(item: WireEvent): void {
    if (this.queue.length >= MAX_QUEUE) {
      this.dropped += 1;
      if (this.dropped === 1 || this.dropped % 1000 === 0) {
        this.log.error(`mcp-intent cloud queue full; ${this.dropped} events dropped so far`);
      }
      return;
    }
    this.queue.push(item);
    this.schedule(this.queue.length >= MAX_BATCH ? 0 : FLUSH_INTERVAL_MS);
  }

  /**
   * Send what is queued now, after any send already in flight, stopping at the first batch kept
   * for retry (for tests and clean shutdowns; it never waits out an outage or a pause).
   */
  async flush(): Promise<void> {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    if (this.sending !== null) await this.sending;
    while (this.queue.length > 0 && Date.now() >= this.pausedUntil) {
      if (!(await this.sendBatch())) break;
    }
    if (this.queue.length > 0) this.schedule(FLUSH_INTERVAL_MS);
  }

  private schedule(delayMs: number): void {
    if (this.timer !== null && delayMs > 0) return;
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.drain();
    }, Math.max(delayMs, this.pausedUntil - Date.now(), 0));
    this.timer.unref?.(); // never keep the process alive for analytics
  }

  private async drain(): Promise<void> {
    if (this.sending !== null) return;
    this.sending = this.sendBatch().then(() => {
      this.sending = null;
      if (this.queue.length > 0) this.schedule(FLUSH_INTERVAL_MS);
    });
    await this.sending;
  }

  /** Posts one batch. Never rejects; false means the batch was put back for retry. */
  private async sendBatch(): Promise<boolean> {
    const batch = this.queue.slice(0, MAX_BATCH);
    this.queue = this.queue.slice(MAX_BATCH);
    const keep = (): false => {
      this.queue = [...batch, ...this.queue];
      return false;
    };
    let response: Response;
    let body = "";
    try {
      response = await this.fetchFn(`${this.endpoint}/v1/events`, {
        method: "POST",
        headers: { Authorization: `Bearer ${this.key}`, "Content-Type": "application/json" },
        body: JSON.stringify(
          this.guidanceSummary !== null && !this.summarySent
            ? { events: batch, guidance: this.guidanceSummary }
            : { events: batch },
        ),
        signal: AbortSignal.timeout(SEND_TIMEOUT_MS),
      });
      body = await response.text(); // read every body so the connection is released
    } catch (err) {
      this.log.error(`mcp-intent cloud unreachable, ${batch.length} events kept for retry: ${String(err)}`);
      return keep();
    }
    if (response.status === 429) {
      this.pausedUntil = Date.now() + RATE_LIMIT_PAUSE_MS;
      this.log.error(`mcp-intent cloud daily limit reached; ${batch.length} events held, retrying in 10 min`);
      return keep();
    }
    if (response.status >= 500) {
      this.log.error(`mcp-intent cloud answered ${response.status}, ${batch.length} events kept for retry`);
      return keep();
    }
    if (response.status >= 400) {
      // A 4xx will not succeed on retry (bad key, malformed batch): drop it loudly.
      this.log.error(`mcp-intent cloud rejected ${batch.length} events with ${response.status}: ${body.slice(0, 200)}`);
    } else {
      this.summarySent = true;
    }
    return true;
  }
}

/**
 * Routes the stated task on the Cloud, so the server needs no model key of its own. Sends the task
 * and the families' names, descriptions and keywords; steps and rules stay on the server. On
 * failure the keyword router answers, and after a repeating failure the Cloud is skipped a minute.
 */
export class CloudRouter implements Router {
  private readonly key: string;
  private readonly endpoint: string;
  private readonly fetchFn: Fetch;
  private readonly log: Logger;
  private readonly fallback = new KeywordRouter();
  private skipUntil = 0;

  constructor(options: CloudOptions = {}) {
    const key = resolveKey(options.apiKey);
    if (!key) throw new Error(`CloudRouter needs an API key: pass apiKey or set ${API_KEY_ENV}`);
    this.key = key;
    this.endpoint = resolveEndpoint(options.endpoint);
    this.fetchFn = options.fetch ?? globalThis.fetch;
    this.log = options.logger ?? console;
  }

  async route(task: string, guidance: Guidance): Promise<string | readonly string[] | null> {
    if (Date.now() < this.skipUntil) return this.fallback.route(task, guidance);
    const families = [...guidance.families.values()].map((f) => ({
      name: f.name,
      when: f.when,
      keywords: [...f.keywords],
    }));
    let status: number | null = null;
    try {
      const response = await this.fetchFn(`${this.endpoint}/v1/route`, {
        method: "POST",
        headers: { Authorization: `Bearer ${this.key}`, "Content-Type": "application/json" },
        body: JSON.stringify({ task: truncate(task, MAX_TASK_CHARS), families }),
        signal: AbortSignal.timeout(ROUTE_TIMEOUT_MS),
      });
      status = response.status;
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const body = (await response.json()) as { family?: unknown; families?: unknown };
      // `families` from the current Cloud; `family` alone from a Cloud before multi-family routing.
      const names = Array.isArray(body.families)
        ? body.families
        : typeof body.family === "string"
          ? [body.family]
          : [];
      const known = names.filter((n): n is string => typeof n === "string" && guidance.families.has(n));
      return [...new Set(known)].slice(0, MAX_FAMILIES);
    } catch (err) {
      if (status === null || CIRCUIT_STATUSES.has(status)) this.skipUntil = Date.now() + CIRCUIT_OPEN_MS;
      this.log.error(`mcp-intent cloud routing failed (${status ?? "network"}), keyword routing answered: ${String(err)}`);
      return this.fallback.route(task, guidance);
    }
  }
}
