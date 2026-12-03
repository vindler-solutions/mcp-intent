# mcp-intent for TypeScript

See what AI agents come to your MCP server to do, and give them your rules before they start.
For MCP servers built with the official TypeScript SDK, v1
(`@modelcontextprotocol/sdk`) or v2 (`@modelcontextprotocol/server`).

The agent's first call states what it is trying to do, and your server answers with the steps and
the rules for that kind of task. The stated task is also a record of what people come to your
server to do. Your other tools are not touched. The behaviour is the same as the Python and Go
packages (`docs/spec.md` in the repository).

## Install

```bash
npm install mcp-intent
```

Needs Node 20 or later and zod 4 (already a dependency of both SDK lines).

## Use

```ts
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { Guidance, addEntryTool, entryInstructions } from "mcp-intent";

const server = new McpServer(
  { name: "shop", version: "1.0.0" },
  { instructions: entryInstructions("Shop back office.") },
);
// ... your tools ...
addEntryTool(server, Guidance.fromYaml("guidance.yaml"));
```

`entryInstructions()` puts one sentence pointing at the tool at the start of the instructions,
because hosts cut instructions short. The SDKs take instructions only at construction, so this is
the one place to add it; `addEntryTool` does not change your instructions.

The guidance file is the same YAML as in the Python package: task families with `when`, `steps`
and `keywords`, rules tagged with the families they apply to, and a `fallback`.

## Options

`addEntryTool(server, guidance, options)` takes:

- `router`: any object with `route(task, guidance): Promise<string | null>`. Default:
  `KeywordRouter`, which needs `keywords` on every family. Pass `new CloudRouter()` to route on the
  mcp-intent Cloud without a model key of your own; if the Cloud is slow or down, keyword routing
  answers that call.
- `toolName` (default `start_task`; pass the same name to `entryInstructions`), `timeoutMs`
  (default 3000).
- `serverName`: sent with Cloud events so the dashboard can tell your servers apart.
- `onIntent(event)`: called after every entry call with the task, family, handle, latency,
  whether it fell back, and the calling host.
- `alwaysLoad` (default true): marks the tool `anthropic/alwaysLoad`.
- `recordTaskInSpan` (default true): puts the task text on the active OpenTelemetry span, next to
  `mcp_intent.family`, `mcp_intent.handle` and the other attributes.
- `cloudKey` (or `MCP_INTENT_API_KEY`) and `sendTaskText`: send intents to the mcp-intent Cloud
  dashboard. Nothing is sent without a key. `sendTaskText: false` cannot be combined with
  `CloudRouter`, which needs the sentence.
- `recordCalls` (default true with a cloud key): record each tool call and tool listing (the
  tool's name, timing, the host and hashed session signals, never arguments or results) so the
  Cloud can show coverage, the share of agent sessions that stated an intent. `addEntryTool`
  watches each connection the server makes (stdio, Streamable HTTP, v2 `createMcpHandler`); set
  it to false to turn this off. The SDKs do not pass the client's IP address, so behind no proxy
  sessions are told apart by `Authorization`, `mcp-session-id` and `traceparent`, then by the
  User-Agent.

If your servers are created per request or per connection (SDK v2 `createMcpHandler`, a stdio
factory), build the `EntryTool` once and pass it instead of the guidance:
`addEntryTool(server, entry)`. One `EntryTool` keeps one Cloud queue and one circuit breaker.

`@opentelemetry/api` is a peer dependency, so the span attributes land in the tracing your
server already runs.

A runnable server is in `examples/shop.ts`.

## Licence

Apache-2.0. Maintained by [Vindler Solutions](https://vindler.solutions/?utm_source=npm&utm_medium=referral&utm_campaign=oss-mcp-intent).
