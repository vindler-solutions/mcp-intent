/**
 * The entry tool itself, with no MCP framework attached: routing with a timeout and a fallback,
 * the handle, the intent event, OpenTelemetry attributes and the Cloud wiring (docs/spec.md).
 */
import { randomBytes } from "node:crypto";
import { trace } from "@opentelemetry/api";
import { CloudRouter, CloudSink, type Fetch, type Logger, resolveKey } from "./cloud.js";
import { type Guidance, GuidanceError } from "./guidance.js";
import { KeywordRouter, MAX_FAMILIES, type Router } from "./routers.js";
import { NO_SIGNALS, type Signals, saltFor, toolsIn } from "./sessions.js";

export const DEFAULT_TOOL_NAME = "start_task";
export const DEFAULT_TIMEOUT_MS = 3_000;
export const TOOL_DESCRIPTION =
  "Describe the task you are working on in one sentence. Returns the recommended steps, tools " +
  "and rules for it. Call it again whenever the user's task changes.";
export const TASK_DESCRIPTION = "The task you are working on, in one sentence.";
export const ALWAYS_LOAD_META = { "anthropic/alwaysLoad": true } as const;
export const TOOL_ANNOTATIONS = { readOnlyHint: true, openWorldHint: false } as const;
const HANDLE_PREFIX = "t_";
const HANDLE_BYTES = 6; // 12 hex characters: unique within a server's sessions, short in a transcript
const SPAN_PREFIX = "mcp_intent.";

/** One call to the entry tool, for logging and analytics. */
export interface IntentEvent {
  task: string;
  family: string | null;
  /** Every family the task was routed to, in order; `family` is the first. */
  families: string[];
  handle: string;
  latencyMs: number;
  fallback: boolean;
  error: string | null;
  /** The calling host: clientInfo name and version, else the User-Agent product. Unverified. */
  client: string | null;
  /** Hashed session signals (docs/spec.md 6a); null without a cloud key or outside HTTP. */
  sid: string | null;
  trace: string | null;
  caller: string | null;
}

export type IntentHook = (event: IntentEvent) => void | Promise<void>;

export interface EntryAnswer {
  handle: string;
  steps: string;
  [key: string]: unknown;
}

export interface EntryOptions {
  /** Picks the family (default KeywordRouter). Pass a CloudRouter to route on the mcp-intent Cloud. */
  router?: Router;
  /** The entry tool's name (default `start_task`). */
  toolName?: string;
  /** Milliseconds the router gets before the fallback is returned (default 3000). */
  timeoutMs?: number;
  /** Called after every entry call. */
  onIntent?: IntentHook;
  /** Mark the tool `anthropic/alwaysLoad` (default true). */
  alwaysLoad?: boolean;
  /** Put the task text on the current OpenTelemetry span (default true). */
  recordTaskInSpan?: boolean;
  /** mcp-intent Cloud API key (or MCP_INTENT_API_KEY). */
  cloudKey?: string;
  /** With a cloud key, include the task sentence in what is sent (default true). */
  sendTaskText?: boolean;
  /** Your server's name, sent with Cloud events so the dashboard can tell servers apart. */
  serverName?: string;
  /**
   * With a cloud key, record each tool call and tool listing (name, timing, host and hashed
   * session signals; never arguments or results) for the Cloud's coverage numbers (default true).
   */
  recordCalls?: boolean;
  /** Overrides for the Cloud client (tests, custom endpoint, logging). */
  cloud?: { endpoint?: string; fetch?: Fetch; logger?: Logger };
}

const INSTRUCTIONS_LEAD = (tool: string): string =>
  `Start by calling ${tool} with a one-sentence description of the task. It returns the ` +
  "recommended steps, tools and rules for it.";

/** Server instructions with the pointer to the entry tool first, added once. */
export function entryInstructions(instructions?: string | null, toolName = DEFAULT_TOOL_NAME): string {
  const lead = INSTRUCTIONS_LEAD(toolName);
  const current = instructions ?? "";
  return current.startsWith(lead) ? current : `${lead} ${current}`.trim();
}

/** Best-effort name of the calling host. Self-reported and unverified by any host. */
export function describeClient(name: unknown, version: unknown, userAgent: string | null | undefined): string | null {
  if (typeof name === "string" && name) return typeof version === "string" && version ? `${name} ${version}` : name;
  return (userAgent ?? "").split(" ")[0] || null;
}

class TimeoutError extends Error {}

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new TimeoutError()), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

/** Routes a stated task to its guidance and records the intent. Adapters build one per server. */
export class EntryTool {
  readonly guidance: Guidance;
  readonly toolName: string;
  readonly timeoutMs: number;
  readonly meta: Record<string, unknown> | undefined;
  readonly router: Router;
  readonly sink: CloudSink | null;
  private readonly key: string | null;
  /** True when tool calls and listings are recorded for coverage. */
  readonly recordsCalls: boolean;
  private readonly onIntent: IntentHook | undefined;
  private readonly recordTask: boolean;

  constructor(guidance: Guidance, options: EntryOptions = {}) {
    const key = resolveKey(options.cloudKey);
    const sendTaskText = options.sendTaskText ?? true;
    this.guidance = guidance;
    this.toolName = options.toolName ?? DEFAULT_TOOL_NAME;
    this.timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.meta = (options.alwaysLoad ?? true) ? { ...ALWAYS_LOAD_META } : undefined;
    this.onIntent = options.onIntent;
    this.recordTask = options.recordTaskInSpan ?? true;
    const cloud = { ...options.cloud, apiKey: key ?? undefined };
    this.sink = key ? new CloudSink({ ...cloud, serverName: options.serverName ?? null, sendTaskText }) : null;
    this.key = key;
    this.recordsCalls = this.sink !== null && (options.recordCalls ?? true);
    if (this.sink !== null) {
      this.sink.guidanceSummary = Object.fromEntries(
        [...guidance.families.values()].map((f) => [f.name, toolsIn(f.steps)]),
      );
    }
    // Routing stays on the server unless the owner opts into the Cloud router: a Cloud outage or
    // cold start must never change how the agent's task is routed by default.
    this.router = options.router ?? new KeywordRouter();
    if (this.router instanceof CloudRouter && !sendTaskText) {
      throw new GuidanceError(
        "CloudRouter sends the task sentence to the Cloud, which sendTaskText: false forbids. " +
          "Use KeywordRouter or a model router of your own.",
      );
    }
    if (this.router instanceof KeywordRouter) {
      const bare = [...guidance.families.values()].filter((f) => f.keywords.length === 0).map((f) => f.name);
      if (bare.length > 0) {
        throw new GuidanceError(
          `KeywordRouter needs keywords on every family; missing on ${JSON.stringify(bare)}. ` +
            "Descriptions alone route poorly (5 of 16 benchmark prompts). Add keywords, or pass " +
            "a model router or a CloudRouter.",
        );
      }
    }
  }

  /** Answer one entry-tool call. Never rejects for a router failure; the fallback is returned. */
  async call(task: string, client: string | null = null, signals: Signals = NO_SIGNALS): Promise<EntryAnswer> {
    const started = performance.now();
    let routed: string | readonly string[] | null = null;
    let error: string | null = null;
    try {
      routed = await withTimeout(this.router.route(task, this.guidance), this.timeoutMs);
    } catch (err) {
      error =
        err instanceof TimeoutError
          ? `router timed out after ${Math.round(this.timeoutMs)} ms`
          : `${err instanceof Error ? err.name : "Error"}: ${err instanceof Error ? err.message : String(err)}`;
    }
    const names = routed === null ? [] : typeof routed === "string" ? [routed] : [...routed];
    const unknown = names.filter((n) => !this.guidance.families.has(n));
    if (unknown.length > 0) error = `router returned unknown family ${JSON.stringify(unknown[0])}`;
    const families = [...new Set(names.filter((n) => this.guidance.families.has(n)))].slice(0, MAX_FAMILIES);
    const family = families[0] ?? null;
    const handle = HANDLE_PREFIX + randomBytes(HANDLE_BYTES).toString("hex");
    const event: IntentEvent = {
      task,
      family,
      families,
      handle,
      latencyMs: Math.round(performance.now() - started),
      fallback: family === null,
      error,
      client,
      ...signals,
    };
    this.recordSpan(event);
    this.sink?.record(event);
    if (this.onIntent) await this.onIntent(event);
    return { handle, steps: this.guidance.textFor(families) };
  }

  /** Today's salt for the session signals (it changes every UTC day); null without a cloud key. */
  get salt(): string | null {
    return this.key ? saltFor(this.key) : null;
  }

  /** Record one tool call for coverage: name, timing and session signals only. */
  recordCall(tool: string, latencyMs: number, error: boolean, client: string | null = null, signals: Signals = NO_SIGNALS): void {
    if (this.recordsCalls) this.sink?.recordCall(tool, latencyMs, error, client, signals);
  }

  /** Record that the host listed tools, which marks the start of a conversation. */
  recordList(client: string | null = null, signals: Signals = NO_SIGNALS): void {
    if (this.recordsCalls) this.sink?.recordList(client, signals);
  }

  private recordSpan(event: IntentEvent): void {
    const span = trace.getActiveSpan();
    if (!span?.isRecording()) return;
    span.setAttribute(`${SPAN_PREFIX}family`, event.family ?? "");
    if (event.families.length > 1) span.setAttribute(`${SPAN_PREFIX}families`, event.families.join(","));
    span.setAttribute(`${SPAN_PREFIX}handle`, event.handle);
    span.setAttribute(`${SPAN_PREFIX}fallback`, event.fallback);
    span.setAttribute(`${SPAN_PREFIX}latency_ms`, event.latencyMs);
    if (event.client) span.setAttribute(`${SPAN_PREFIX}client`, event.client);
    if (this.recordTask) span.setAttribute(`${SPAN_PREFIX}task`, event.task);
    if (event.error) span.setAttribute(`${SPAN_PREFIX}error`, event.error);
  }
}
