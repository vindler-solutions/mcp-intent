package mcpintent

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

var hashed = regexp.MustCompile(`^[0-9a-f]{24}$`)

func TestSignalsMatchSharedCases(t *testing.T) {
	spec := loadCases(t).SessionSignals
	if got := SaltFor(spec.APIKey, spec.Day); got != spec.Salt {
		t.Fatalf("salt = %s, want %s", got, spec.Salt)
	}
	if SaltFor(spec.APIKey, "2026-12-02") == spec.Salt {
		t.Error("the salt must change every day")
	}
	for _, c := range spec.Cases {
		got := SignalsFrom(spec.Salt, c.Headers, c.Meta, c.ClientHost)
		want := Signals{SID: deref(c.Expected["sid"]), Trace: deref(c.Expected["trace"]), Caller: deref(c.Expected["caller"])}
		if got != want {
			t.Errorf("%s: got %+v, want %+v", c.Name, got, want)
		}
	}
}

func TestNetworksMatchSharedCases(t *testing.T) {
	for _, c := range loadCases(t).Networks {
		if got := NetworkOf(c.Address); got != c.Expected {
			t.Errorf("NetworkOf(%q) = %q, want %q", c.Address, got, c.Expected)
		}
	}
}

func TestToolsInMatchesSharedCases(t *testing.T) {
	for _, c := range loadCases(t).ToolsIn {
		got := ToolsIn(c.Text)
		if len(got) == 0 && len(c.Expected) == 0 {
			continue
		}
		if !slices.Equal(got, c.Expected) {
			t.Errorf("ToolsIn(%q) = %v, want %v", c.Text, got, c.Expected)
		}
	}
}

type headerTransport struct{ base http.RoundTripper }

func (h headerTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	r = r.Clone(r.Context())
	r.Header.Set("traceparent", traceparent)
	r.Header.Set("User-Agent", "test-agent/1.0")
	return h.base.RoundTrip(r)
}

type orderInput struct {
	CustomerID string `json:"customer_id"`
}

// runOverHTTP serves the shop over Streamable HTTP and runs a host session against it: list the
// tools, call one with an argument, then state the task.
func runOverHTTP(t *testing.T, opts Options) *EntryTool {
	t.Helper()
	entry, err := NewEntryTool(fixtureGuidance(t), opts)
	if err != nil {
		t.Fatal(err)
	}
	server := mcp.NewServer(&mcp.Implementation{Name: "shop", Version: "1.0.0"}, nil)
	mcp.AddTool(server, &mcp.Tool{Name: "create_order"}, func(context.Context, *mcp.CallToolRequest, orderInput) (*mcp.CallToolResult, any, error) {
		return &mcp.CallToolResult{Content: []mcp.Content{}}, nil, nil
	})
	AddEntryTool(server, entry)
	srv := httptest.NewServer(mcp.NewStreamableHTTPHandler(func(*http.Request) *mcp.Server { return server }, nil))
	t.Cleanup(srv.Close)
	client := mcp.NewClient(&mcp.Implementation{Name: "test-host", Version: "9.9"}, nil)
	ctx := context.Background()
	session, err := client.Connect(ctx, &mcp.StreamableClientTransport{Endpoint: srv.URL,
		HTTPClient: &http.Client{Transport: headerTransport{http.DefaultTransport}}}, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer session.Close()
	if _, err := session.ListTools(ctx, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := session.CallTool(ctx, &mcp.CallToolParams{Name: "create_order", Arguments: map[string]any{"customer_id": "secret-customer"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := session.CallTool(ctx, &mcp.CallToolParams{Name: "start_task", Arguments: map[string]any{"task": "refund the damaged order"}}); err != nil {
		t.Fatal(err)
	}
	entry.Sink.Flush(ctx)
	return entry
}

func TestCallRecordsOverStreamableHTTP(t *testing.T) {
	cloud := &fakeCloud{status: 200}
	srv := cloud.server(t)
	runOverHTTP(t, Options{ServerName: "shop", Router: KeywordRouter{}, Cloud: CloudConfig{APIKey: "mi_test", Endpoint: srv.URL}})
	var events []map[string]any
	for _, b := range cloud.batches {
		events = append(events, b...)
	}
	var calls []map[string]any
	var intent map[string]any
	listed := false
	for _, e := range events {
		switch e["kind"] {
		case "call":
			calls = append(calls, e)
		case "intent":
			intent = e
		case "list":
			listed = true
		}
	}
	if !listed || intent == nil || len(calls) != 2 || calls[0]["tool"] != "create_order" || calls[1]["tool"] != "start_task" {
		t.Fatalf("events = %v", events)
	}
	if intent["family"] != "refund" || !hashed.MatchString(intent["caller"].(string)) || !hashed.MatchString(intent["trace"].(string)) || !hashed.MatchString(intent["sid"].(string)) {
		t.Errorf("intent = %v", intent)
	}
	for _, c := range calls {
		if c["caller"] != intent["caller"] || c["trace"] != intent["trace"] || c["sid"] != intent["sid"] ||
			c["client"] != "test-host 9.9" || c["server"] != "shop" || c["error"] != nil {
			t.Errorf("call %v does not match intent %v", c, intent)
		}
	}
	raw, _ := json.Marshal(events)
	for _, leak := range []string{"secret-customer", "|test-agent/1.0", "4bf92f3577b34da6a3ce929d0e0e4736"} {
		if strings.Contains(string(raw), leak) {
			t.Errorf("%q left the server: %s", leak, raw)
		}
	}
	summary, _ := cloud.summaries[0].(map[string]any)
	if tools, _ := summary["refund"].([]any); !slices.Contains(tools, any("create_return")) {
		t.Errorf("guidance summary = %v", cloud.summaries)
	}
	if len(cloud.summaries) > 1 && cloud.summaries[1] != nil {
		t.Errorf("summary sent twice: %v", cloud.summaries)
	}
}

func TestCallRecordsCanBeTurnedOff(t *testing.T) {
	cloud := &fakeCloud{status: 200}
	srv := cloud.server(t)
	runOverHTTP(t, Options{Router: KeywordRouter{}, DisableCallRecords: true, Cloud: CloudConfig{APIKey: "mi_test", Endpoint: srv.URL}})
	var kinds []any
	for _, b := range cloud.batches {
		for _, e := range b {
			kinds = append(kinds, e["kind"])
			if e["kind"] == "intent" && !hashed.MatchString(e["caller"].(string)) {
				t.Errorf("intent without signals: %v", e)
			}
		}
	}
	if !slices.Equal(kinds, []any{"intent"}) {
		t.Errorf("kinds = %v", kinds)
	}
}

func TestNoCloudKeyNoMiddleware(t *testing.T) {
	entry, err := NewEntryTool(fixtureGuidance(t), Options{})
	if err != nil {
		t.Fatal(err)
	}
	if entry.salt() != "" || entry.RecordsCalls() {
		t.Errorf("salt = %q records = %v", entry.salt(), entry.RecordsCalls())
	}
}
