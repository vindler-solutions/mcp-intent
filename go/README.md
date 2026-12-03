# mcp-intent for Go

See what AI agents come to your MCP server to do, and give them your rules before they start.
For MCP servers built with the official Go SDK
(`github.com/modelcontextprotocol/go-sdk`).

The agent's first call states what it is trying to do, and your server answers with the steps and
the rules for that kind of task. The stated task is also a record of what people come to your
server to do. Your other tools are not touched. The behaviour is the same as the Python and
TypeScript packages (`docs/spec.md` in the repository).

## Install

```bash
go get github.com/vindler-solutions/mcp-intent/go
```

## Use

```go
guidance, err := mcpintent.LoadGuidance("guidance.yaml")
if err != nil {
	log.Fatal(err)
}
entry, err := mcpintent.NewEntryTool(guidance, mcpintent.Options{ServerName: "shop"})
if err != nil {
	log.Fatal(err)
}
server := mcp.NewServer(&mcp.Implementation{Name: "shop", Version: "1.0.0"},
	&mcp.ServerOptions{Instructions: entry.Instructions("Shop back office.")})
// ... your tools ...
mcpintent.AddEntryTool(server, entry)
```

The Go SDK takes instructions only at construction, so pass `entry.Instructions(...)` there: it
puts one sentence pointing at the tool first, because hosts cut instructions short.

The guidance file is the same YAML as in the Python package: task families with `when`, `steps`
and `keywords`, rules tagged with the families they apply to, and a `fallback`.

## Options

`mcpintent.Options` (the zero value is the default):

- `Router`: any `mcpintent.Router` (or `RouterFunc`). Default: `KeywordRouter`, which needs
  `keywords` on every family. Set a router from `mcpintent.NewCloudRouter` to route on the
  mcp-intent Cloud without a model key of your own; if the Cloud is slow or down, keyword routing
  answers that call.
- `ToolName` (default `start_task`), `Timeout` (default 3s).
- `OnIntent`: called after every entry call with the task, family, handle, latency, whether it
  fell back, and the calling host.
- `DisableAlwaysLoad`, `OmitTaskFromSpan`: turn off the `anthropic/alwaysLoad` mark and the task
  text on the OpenTelemetry span.
- `Cloud.APIKey` (or `MCP_INTENT_API_KEY`) and `KeepTaskTextLocal`: send intents to the
  mcp-intent Cloud dashboard. Nothing is sent without a key. `KeepTaskTextLocal` cannot be
  combined with a `CloudRouter`, which needs the sentence. `entry.Sink.Flush(ctx)` sends what is queued before shutdown.
- `DisableCallRecords`: with a Cloud key, `AddEntryTool` adds receiving middleware that records
  each tool call and tool listing (the tool's name, timing, the host and hashed session signals,
  never arguments or results) so the Cloud can show coverage, the share of agent sessions that
  stated an intent. Set this to turn it off. The SDK does not pass the client's IP address, so
  behind no proxy sessions are told apart by `Authorization`, `Mcp-Session-Id` and `traceparent`,
  then by the User-Agent.

A runnable server is in `examples/shop/`.

## Licence

Apache-2.0. Maintained by [Vindler Solutions](https://vindler.solutions/?utm_source=github&utm_medium=referral&utm_campaign=oss-mcp-intent).
