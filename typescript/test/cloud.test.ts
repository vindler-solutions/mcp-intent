import { describe, expect, it } from "vitest";
import { CloudRouter, CloudSink, EntryTool, Guidance, type IntentEvent } from "../src/index.js";

const GUIDANCE = Guidance.fromObject({
  families: {
    refund: { when: "a customer wants money back", keywords: ["refund"], steps: "1. create_return" },
    new_order: { when: "placing an order", keywords: ["order for"], steps: "1. create_order" },
  },
  fallback: "Read before you write.",
});

class FakeCloud {
  batches: Record<string, unknown>[][] = [];
  routes: Record<string, unknown>[] = [];
  auth: string[] = [];
  constructor(
    public status = 200,
    public family: string | null = "refund",
    public down = false,
  ) {}
  fetch = async (url: string | URL | Request, init?: RequestInit): Promise<Response> => {
    if (this.down) throw new TypeError("fetch failed");
    this.auth.push(new Headers(init?.headers).get("authorization") ?? "");
    const body = JSON.parse(String(init?.body));
    if (String(url).endsWith("/v1/events")) {
      this.batches.push(body.events);
      return Response.json({ accepted: body.events.length }, { status: this.status });
    }
    this.routes.push(body);
    return Response.json({ family: this.family }, { status: this.status });
  };
}

const silent = { errors: [] as string[], error(m: string) { this.errors.push(m); } };
const event = (task = "refund order 7"): IntentEvent => ({
  task, family: "refund", families: ["refund"], handle: "t_1", latencyMs: 12, fallback: false, error: null,
  client: "claude-code 2.1", sid: null, trace: null, caller: null,
});

describe("CloudSink", () => {
  it("sends a batch with the key, server and snake_case fields", async () => {
    const cloud = new FakeCloud();
    const sink = new CloudSink({ apiKey: "mi_test", serverName: "shop", fetch: cloud.fetch, logger: silent });
    sink.record(event());
    await sink.flush();
    expect(cloud.auth).toEqual(["Bearer mi_test"]);
    expect(cloud.batches[0]?.[0]).toMatchObject({ server: "shop", task: "refund order 7", latency_ms: 12, client: "claude-code 2.1" });
    expect(typeof cloud.batches[0]?.[0]?.["ts"]).toBe("string");
  });

  it("keeps task text local when asked", async () => {
    const cloud = new FakeCloud();
    const sink = new CloudSink({ apiKey: "k", sendTaskText: false, fetch: cloud.fetch, logger: silent });
    sink.record(event());
    await sink.flush();
    expect(cloud.batches[0]?.[0]?.["task"]).toBeNull();
  });

  it("keeps events on 5xx and network errors, drops them loudly on 4xx", async () => {
    const logger = { errors: [] as string[], error(m: string) { this.errors.push(m); } };
    const cloud = new FakeCloud(503);
    const sink = new CloudSink({ apiKey: "k", fetch: cloud.fetch, logger });
    sink.record(event());
    await sink.flush();
    cloud.status = 200;
    await sink.flush();
    expect(cloud.batches).toHaveLength(2);
    cloud.down = true;
    sink.record(event());
    await sink.flush();
    cloud.down = false;
    cloud.status = 401;
    await sink.flush();
    expect(cloud.batches).toHaveLength(3);
    await sink.flush();
    expect(cloud.batches).toHaveLength(3);
    expect(logger.errors.some((m) => m.includes("rejected"))).toBe(true);
  });

  it("needs a key", () => {
    const saved = process.env["MCP_INTENT_API_KEY"];
    delete process.env["MCP_INTENT_API_KEY"];
    expect(() => new CloudSink({})).toThrow(/API key/);
    if (saved !== undefined) process.env["MCP_INTENT_API_KEY"] = saved;
  });
});

describe("CloudRouter", () => {
  it("sends families without steps and returns the answer", async () => {
    const cloud = new FakeCloud();
    const router = new CloudRouter({ apiKey: "k", fetch: cloud.fetch, logger: silent });
    expect(await router.route("money back please", GUIDANCE)).toEqual(["refund"]);
    expect(cloud.routes[0]).toEqual({
      task: "money back please",
      families: [
        { name: "refund", when: "a customer wants money back", keywords: ["refund"] },
        { name: "new_order", when: "placing an order", keywords: ["order for"] },
      ],
    });
  });

  it("falls back to keywords and opens the circuit on a repeating failure", async () => {
    const cloud = new FakeCloud(429);
    const router = new CloudRouter({ apiKey: "k", fetch: cloud.fetch, logger: silent });
    expect(await router.route("order for Pinecrest", GUIDANCE)).toBe("new_order");
    expect(await router.route("order for Pinecrest", GUIDANCE)).toBe("new_order");
    expect(cloud.routes).toHaveLength(1);
  });

  it("ignores a family the guidance does not have", async () => {
    const cloud = new FakeCloud(200, "nope");
    const router = new CloudRouter({ apiKey: "k", fetch: cloud.fetch, logger: silent });
    expect(await router.route("x", GUIDANCE)).toEqual([]);
  });
});

describe("EntryTool with a cloud key", () => {
  it("routes on the Cloud when opted in and sends the event", async () => {
    const cloud = new FakeCloud();
    const router = new CloudRouter({ apiKey: "k", fetch: cloud.fetch, logger: silent });
    const entry = new EntryTool(GUIDANCE, { cloudKey: "k", serverName: "shop", router, cloud: { fetch: cloud.fetch, logger: silent } });
    const answer = await entry.call("money back", "host 1");
    await entry.sink?.flush();
    expect(answer.steps).toBe("1. create_return");
    expect(cloud.routes).toHaveLength(1);
    expect(cloud.batches[0]?.[0]).toMatchObject({ family: "refund", server: "shop", client: "host 1" });
  });

  it("routes locally with a key alone", async () => {
    const cloud = new FakeCloud();
    const entry = new EntryTool(GUIDANCE, { cloudKey: "k", cloud: { fetch: cloud.fetch, logger: silent } });
    await entry.call("refund it");
    await entry.sink?.flush();
    expect(cloud.routes).toHaveLength(0);
    expect(cloud.batches).toHaveLength(1);
  });

  it("refuses a CloudRouter when task text stays local", () => {
    const router = new CloudRouter({ apiKey: "k", logger: silent });
    expect(() => new EntryTool(GUIDANCE, { cloudKey: "k", sendTaskText: false, router })).toThrow(/sendTaskText/);
  });

  it("routes locally when task text stays local", async () => {
    const cloud = new FakeCloud();
    const entry = new EntryTool(GUIDANCE, { cloudKey: "k", sendTaskText: false, cloud: { fetch: cloud.fetch, logger: silent } });
    await entry.call("refund it");
    expect(cloud.routes).toHaveLength(0);
  });
});

describe("CloudSink lifecycle (review regressions)", () => {
  it("flush waits for a send already in flight", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => (release = r));
    const posted: number[] = [];
    const fetchFn = async (_u: string | URL | Request, init?: RequestInit): Promise<Response> => {
      await gate;
      posted.push(JSON.parse(String(init?.body)).events.length);
      return Response.json({ accepted: 1 });
    };
    const sink = new CloudSink({ apiKey: "k", fetch: fetchFn, logger: silent });
    for (let i = 0; i < 200; i++) sink.record(event());
    await new Promise((r) => setTimeout(r, 10)); // the full batch triggers a send at once
    const flushed = sink.flush();
    release();
    await flushed;
    expect(posted).toEqual([200]);
  });

  it("re-arms the timer when flush keeps a batch for retry", async () => {
    const cloud = new FakeCloud(503);
    const sink = new CloudSink({ apiKey: "k", fetch: cloud.fetch, logger: silent });
    sink.record(event());
    await sink.flush();
    expect((sink as unknown as { timer: unknown }).timer).not.toBeNull();
  });

  it("never rejects when a 4xx body cannot be read", async () => {
    const fetchFn = async (): Promise<Response> => {
      const r = new Response(null, { status: 400 });
      Object.defineProperty(r, "text", { value: () => Promise.reject(new Error("socket hang up")) });
      return r;
    };
    const sink = new CloudSink({ apiKey: "k", fetch: fetchFn, logger: silent });
    sink.record(event());
    await expect(sink.flush()).resolves.toBeUndefined();
  });

  it("cuts long task text by code points", async () => {
    const cloud = new FakeCloud();
    const sink = new CloudSink({ apiKey: "k", fetch: cloud.fetch, logger: silent });
    sink.record(event("a".repeat(999) + "\u{1F600}\u{1F600}"));
    await sink.flush();
    expect(Array.from(String(cloud.batches[0]?.[0]?.["task"]))).toHaveLength(1000);
    expect(String(cloud.batches[0]?.[0]?.["task"]).endsWith("\u{1F600}")).toBe(true);
  });
});
