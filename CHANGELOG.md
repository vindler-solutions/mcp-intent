# Changelog

Newest first. Versions follow semantic versioning.

## 0.1.2 (2026-12-02)

- README and package descriptions: a plain opening line, and the PyPI and Python badges
  fixed on GitHub (they showed the "not found" image cached before the first publish).

## 0.1.1 (2026-12-02)

- Package metadata: the homepage link on PyPI and npm points to
  https://vindler.solutions/mcp-intent, without tracking parameters.

## 0.1.0 (2026-12-02)

First public release: Python (`mcp-intent` on PyPI, FastMCP and official SDK adapters), TypeScript (`mcp-intent` on npm, official SDK v1 and v2) and Go (`github.com/vindler-solutions/mcp-intent/go`, official go-sdk), with a shared spec and test fixtures.

- Routing on the Cloud is opt-in: a Cloud key alone sends events but routes with the keyword
  router on your server. Pass `CloudRouter()` to route on the Cloud. A free-tier cold start or
  an outage used to switch routing quietly to keywords; now nothing changes routing unless you
  choose it. A `CloudRouter` with task text kept local is refused at start.
- Call records in TypeScript and Go: with a Cloud key, both packages now record tool calls and
  tool listings with hashed session signals, like the Python package, so coverage works for
  servers on any of the three SDKs. Intent events carry the same signals. TypeScript watches
  each connection's transport (SDK v1 and v2); Go adds receiving middleware.
- Session signals are harder to reverse: the salt changes every UTC day, and a client address is
  cut to its network (/24 for IPv4, /48 for IPv6) before hashing.
- Multi-family routing: a compound task ("refund this, then reroute that") can be routed to up to
  three families; the answer gives each family's steps and the rules of all of them, and events
  carry `families`. Model routers (Claude, Cloud) use it; the keyword router stays single.
- Intent coverage: with a Cloud key, each tool call and tool listing is recorded (name, timing,
  host and hashed session signals; never arguments), so the Cloud can measure how many sessions
  stated an intent and infer what the others came to do. `record_calls=False` turns it off.
- The entry tool's description asks the agent to call it again when the user's task changes.
- The first Cloud batch carries a guidance summary: the tool names each family's steps mention.

- Cloud sink: a background sender cancelled at shutdown, or abandoned when its event loop
  closes, no longer restarts itself or raises during cleanup. `CloudSink.aclose()` and
  `EntryTool.aclose()` send what is queued and stop the sender.
- Three packages, one version: Python (FastMCP 4 and the official SDK's `MCPServer`, as extras
  `mcp-intent[fastmcp]` and `mcp-intent[mcp]`), TypeScript for the official SDK v1 and v2 (npm
  `mcp-intent`), Go for the official Go SDK. The Python core no longer depends on any framework;
  `EntryTool` can be registered on any server by hand.
- `docs/spec.md` describes the entry tool, the event, the span attributes and the Cloud HTTP API;
  `spec/fixtures/` holds the cases every package's tests read.
- Cloud clients: `flush()` waits for a send in flight and returns during an outage; an
  unreadable routing answer falls back to keywords. A router timeout reads `after <ms> ms`.
  `add_entry_tool` recognises subclasses of FastMCP and `MCPServer`. TypeScript `addEntryTool`
  accepts a prebuilt `EntryTool` for per-request servers.
- `entry_instructions()` / `entryInstructions()` / `entry.Instructions()` for servers that take
  instructions only at construction. Packages use public SDK API only: `MCPServer` without the
  pointer is refused at registration; TypeScript never touches instructions and takes
  `serverName` as an option.
- `add_entry_tool` registers an intent-first entry tool on a FastMCP 4 server: task families
  with steps, tagged rules, a fallback, an optional handle, a router timeout.
- `Guidance` loads and validates the guidance file (YAML or a mapping).
- Routers: `KeywordRouter` (default, needs keywords on every family) and `AnthropicRouter`
  (`mcp-intent[anthropic]`).
- `on_intent` hook and `mcp_intent.*` OpenTelemetry span attributes.
- Example server in `examples/shop/`.
- mcp-intent Cloud: `cloud_key` (or `MCP_INTENT_API_KEY`) sends intent events to the hosted
  dashboard in the background and turns on hosted routing (`CloudSink`, `CloudRouter`);
  `send_task_text=False` keeps task text local. Events carry the calling host.
- Requires Python 3.11 or later.
- README: badges, a Contributing section; benchmark figures moved to the published write-up.
