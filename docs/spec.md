# The mcp-intent entry tool: specification

Version 0.2, 2026-12-01 (0.2: the description asks for a new call when the task changes; section 6a). The Python, TypeScript and Go packages implement this document, and their
tests read the shared cases in `spec/fixtures/`. A server in any other language can implement it by
hand: it is one tool, one sentence of instructions and, optionally, two HTTP calls.

## 1. The tool

| Field | Value |
|---|---|
| name | `start_task` (configurable) |
| description | `Describe the task you are working on in one sentence. Returns the recommended steps, tools and rules for it. Call it again whenever the user's task changes.` |
| input schema | `{"type": "object", "properties": {"task": {"type": "string", "description": "The task you are working on, in one sentence."}}, "required": ["task"]}` |
| annotations | `{"readOnlyHint": true, "openWorldHint": false}` |
| `_meta` | `{"anthropic/alwaysLoad": true}` (optional, on by default): hosts that defer tool definitions still show the tool at session start |

The server must not change any other tool: nothing is added to their schemas, and no tool requires
the handle. The tool list is not altered as a side effect of a call (MCP 2026-07-28).

## 2. Server instructions

The server instructions start with this sentence, followed by a space and the server's own
instructions:

> Start by calling start_task with a one-sentence description of the task. It returns the
> recommended steps, tools and rules for it.

It goes first because hosts truncate instructions (Claude Code keeps 4,096 characters; ChatGPT
weighs the first 512). If the instructions already start with it, it is not added again.

## 3. The answer

A call returns structured content:

```json
{"handle": "t_3f9a0c41b2de", "steps": "1. get_order ...\n\nRules that apply:\n- ..."}
```

- `handle`: `t_` followed by 12 lowercase hex characters from a secure random source. Optional for
  the agent to pass anywhere; nothing requires it.
- `steps`: the family's `steps` with surrounding whitespace removed. If any rule is tagged with the
  family, a blank line, `Rules that apply:`, and one `- <rule text>` line per rule, in file order.
  When no family is chosen, the `fallback` text with surrounding whitespace removed.
- When the task was routed to several families (section 5), each family's steps with surrounding
  whitespace removed, under a line `<family name>:`, in the routed order, separated by blank
  lines; then, if any rule is tagged with any of them, a blank line, `Rules that apply:`, and one
  `- <rule text>` line per such rule, each rule once, in file order.

Exact expected texts are in `spec/fixtures/cases.json` (`text_for`, `text_for_many`).

## 4. Guidance file

YAML (or the same mapping in code):

```yaml
families:
  <name>:
    when: <one line describing the family, read by routers>   # required
    steps: <text returned for the family>                     # required
    keywords: [<phrase>, ...]                                 # optional; lower-cased on load
rules:
  - text: <rule>
    families: [<name>, ...]                                   # each must exist
fallback: <text>        # default: "Read the relevant records before changing anything, make the
                        # change with the matching tool, and confirm the result before you finish."
```

Refused at load: no families; a family without `when` or `steps`; a rule without `text` or
`families`; a rule tagged with a family that does not exist.

## 5. Routing

A router takes the task sentence and the guidance and returns a family name, several family names
in the order the task asks for them (at most 3), or none. Several names is for a compound task
("refund order 1033, then reroute 1090"); most tasks get one. Unknown names are dropped and
reported in the event's `error`, duplicates are dropped, and at most 3 are kept.

- The call runs with a timeout (3 seconds by default). A timeout, an exception, or a name that is
  not a family gives the fallback answer, and the reason is recorded on the event's `error`
  (a timeout reads `router timed out after <ms> ms` in every package). The agent's call never fails
  because of the router.
- **Keyword router** (the default, with or without a Cloud key). Lower-case the task. Words are runs of
  `[a-z0-9]`, minus the stop words listed in the Python source (`routers.py`). For each family:
  score = 3 x (number of its keywords found as substrings of the task) + the sum, over words the
  task shares with the family's `when` and its name (underscores read as spaces), of
  `ln((n + 1) / c)`, where n is the number of families and c the number of families whose
  vocabulary has that word. The highest score above zero wins; on a tie the first family in file
  order wins. A keyword router refuses to start if any family has no keywords.
- **Model routers** (the Claude router, and the Cloud's hosted router) ask the model with the
  prompt in `mcp_intent/anthropic_router.py` and read its answer as comma-separated names: known
  names only, first mention kept, at most 3 (`spec/fixtures/cases.json`, `route_answer`). On the
  benchmark's stated tasks this keeps 92% of single-goal tasks at exactly the right one family and
  routes 96% of two-goal runs to both families.
- **Cloud router**: section 8. Opt-in only: a Cloud key alone never moves routing off the
  server. A Cloud router combined with keeping task text local (`send_task_text=False`,
  `sendTaskText: false`, `KeepTaskTextLocal`) is refused at construction.

## 6. Intent event

After each call, one event:

| Field | Type | Notes |
|---|---|---|
| `task` | string | the sentence as sent |
| `family` | string or null | the first family; null on fallback |
| `families` | list of strings | every family the task was routed to, in order; empty on fallback |
| `handle` | string | |
| `latency_ms` | integer | routing time |
| `fallback` | boolean | true when no family was chosen |
| `error` | string or null | why routing failed, if it did |
| `client` | string or null | the calling host, see below |

With a Cloud key, the event also carries the hashed session signals `sid`, `trace` and
`caller` (section 6a); without one they are null.

`client` is the initialize `clientInfo` (on 2026-07-28 connections, the `clientInfo` in the request
`_meta` envelope) as `"<name> <version>"`, or `"<name>"` without a version; without clientInfo, the
first space-separated token of the HTTP `User-Agent`; otherwise null. It is self-reported by the
host and unverified.

## 6a. Session signals and call records (Cloud only)

Implemented in all three packages, tested against `session_signals` and `tools_in` in
`spec/fixtures/cases.json`. Nothing in this section is sent without a Cloud key, and call records
can be turned off by the owner (`record_calls=False` in Python, `recordCalls: false` in
TypeScript, `DisableCallRecords` in Go). The client host is used for `caller` only where the
framework exposes it (Python); TypeScript and Go fall back to `X-Forwarded-For`, then the
User-Agent alone.

Signals, computed per request and hashed as the first 24 hex characters of
`sha256("<salt>:<value>")`, where salt = `sha256("mcp-intent-session-salt:<api key>:<UTC date
YYYY-MM-DD>")` as hex. The salt changes every UTC day, so hashes cannot be linked across days (a
session running across midnight UTC splits in two). The Cloud sees the API key, so it could
recompute the salt and try every IPv4 address; that is why the address is cut to its network
before hashing (`networks` in the fixtures): a reversed hash names a /24 or /48, not a host.

| Signal | Source | Use in the Cloud |
|---|---|---|
| `sid` | the `mcp-session-id` header, else `openai/session` in the request `_meta` | exact session |
| `trace` | the trace id (second field) of a valid W3C `traceparent` header | session, when it repeats across rows |
| `caller` | `auth:<Authorization header>`, else `ip:<network of the first X-Forwarded-For or the client host>|<User-Agent>`; the network is `a.b.c.0/24` for IPv4 and IPv4-mapped IPv6, and the first three groups (lower-case hex, no leading zeros) plus `::/48` for IPv6, empty for anything that is not an address | session, split by a 10-minute quiet gap and by tool listings |

Records, in the same `POST /v1/events` batches:

- **Call**, after every `tools/call`: `{"kind": "call", "ts", "tool", "latency_ms", "error": "error" | null, "client", "server", "sid", "trace", "caller"}`. Never the arguments or the result.
- **Listing**, after every `tools/list`: `{"kind": "list", "ts", "client", "server", "sid", "trace", "caller"}`. Hosts list tools when a conversation starts.

The first batch a client sends successfully also carries `"guidance": {"<family>": ["<tool>", ...]}`:
the identifiers with an underscore found in each family's `steps`. Steps and rules are never sent.

## 7. OpenTelemetry

When a span is recording, the call sets on the current span: `mcp_intent.family` (empty string on
fallback), `mcp_intent.families` (comma-separated, when there is more than one), `mcp_intent.handle`, `mcp_intent.fallback`, `mcp_intent.latency_ms`, and when present
`mcp_intent.client`, `mcp_intent.error`, and `mcp_intent.task` (unless turned off by the owner).

## 8. mcp-intent Cloud HTTP API

Base URL `https://app.mcp-intent.com` (override with `MCP_INTENT_ENDPOINT`). Every call sends
`Authorization: Bearer <key>`; the key comes from the owner (`MCP_INTENT_API_KEY`). Nothing is sent
without a key.

`POST /v1/events` with `{"events": [<event>, ...]}`, at most 500 per batch. Each intent event is
section 6's fields plus `ts` (ISO 8601 with offset) and `server` (the server's name); `kind` is
`"intent"` when present. Call and listing records are in section 6a; ten of them count as one event
against the daily limit. `task` may be null to
keep task text on the owner's side; it is cut to 1,000 characters. Answers: 200
`{"accepted": n}`; 401 bad key; 413 batch too large; 429 daily limit (hold events and retry after
minutes); 5xx retry. Clients send in the background, batch up to 200, flush every 2 seconds, keep
at most 10,000 events while the Cloud is unreachable, and never let a Cloud failure reach the
agent. A flush for shutdown waits for a send already in flight, then sends what is queued and
stops at the first batch kept for retry; it never waits out an outage or a pause.

`POST /v1/route` with `{"task": "<sentence>", "families": [{"name", "when", "keywords"}]}` (at most
100 families; steps and rules are never sent). Answer 200 `{"family": "<name>" | null,
"families": ["<name>", ...]}`; clients read `families` and fall back to `family` for a Cloud that
does not send it. Clients use
a 2.5 second timeout and, where the HTTP client has one, a 1 second connect timeout (TypeScript's
fetch has none). On a network failure or a 401, 403, 429 or 503, route with the keyword router and
skip the Cloud for 60 seconds; on any other error, including an answer that is not JSON, the
keyword router answers that call. A caller's own cancellation does not count as a Cloud failure.

## 9. Framework notes

| Framework | Package | Registration |
|---|---|---|
| FastMCP 4 (Python) | `mcp-intent[fastmcp]` | `add_entry_tool(mcp, guidance)` |
| Official Python SDK 2 (`MCPServer`) | `mcp-intent[mcp]` | `add_entry_tool(mcp, guidance)`; instructions through `entry_instructions()` at construction (checked, refused if missing) |
| Official TypeScript SDK v1 (`McpServer`) and v2 | npm `mcp-intent` | `addEntryTool(server, guidance)`; instructions through `entryInstructions()` at construction |
| Official Go SDK (`modelcontextprotocol/go-sdk`) | `github.com/vindler-solutions/mcp-intent/go` | `mcpintent.AddEntryTool(server, entry)`; instructions through `entry.Instructions()` at construction |

Packages use each SDK's public API only. Where an SDK takes instructions only at construction, the
package offers the helper and never writes the SDK's internal state; where it can read them back
(Python `MCPServer`), it checks and refuses to start without the pointer.

The Go SDK serialises `idempotentHint: false` with every annotation set and declares an output
schema for the answer; both are harmless to hosts. A framework that cannot take a tool `_meta`
skips `anthropic/alwaysLoad`; the tool still works.
