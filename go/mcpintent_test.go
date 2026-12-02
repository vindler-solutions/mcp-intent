package mcpintent

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"slices"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
)

const fixtures = "../spec/fixtures/"
const instructions = "Shop back office."

type cases struct {
	Tool struct {
		Name             string         `json:"name"`
		Description      string         `json:"description"`
		Annotations      map[string]any `json:"annotations"`
		InstructionsLead string         `json:"instructions_lead"`
		HandlePattern    string         `json:"handle_pattern"`
	} `json:"tool"`
	SessionSignals struct {
		APIKey string `json:"api_key"`
		Day    string `json:"day"`
		Salt   string `json:"salt"`
		Cases  []struct {
			Name       string             `json:"name"`
			Headers    map[string]string  `json:"headers"`
			Meta       map[string]any     `json:"meta"`
			ClientHost string             `json:"client_host"`
			Expected   map[string]*string `json:"expected"`
		} `json:"cases"`
	} `json:"session_signals"`
	Networks []struct {
		Address  string `json:"address"`
		Expected string `json:"expected"`
	} `json:"networks"`
	ToolsIn []struct {
		Text     string   `json:"text"`
		Expected []string `json:"expected"`
	} `json:"tools_in"`
	TextFor        map[string]string   `json:"text_for"`
	TextForMany    map[string]string   `json:"text_for_many"`
	RouteAnswer    map[string][]string `json:"route_answer"`
	MaxFamilies    int                 `json:"max_families"`
	KeywordRouting []struct {
		Task   string  `json:"task"`
		Family *string `json:"family"`
	} `json:"keyword_routing"`
	InvalidGuidance []struct {
		Why      string          `json:"why"`
		Guidance json.RawMessage `json:"guidance"`
	} `json:"invalid_guidance"`
	Caller []struct {
		Name      *string `json:"name"`
		Version   *string `json:"version"`
		UserAgent *string `json:"user_agent"`
		Expected  *string `json:"expected"`
	} `json:"caller"`
}

func loadCases(t *testing.T) cases {
	t.Helper()
	data, err := os.ReadFile(fixtures + "cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var c cases
	if err := json.Unmarshal(data, &c); err != nil {
		t.Fatal(err)
	}
	return c
}

func fixtureGuidance(t *testing.T) *Guidance {
	t.Helper()
	g, err := LoadGuidance(fixtures + "guidance.yaml")
	if err != nil {
		t.Fatal(err)
	}
	return g
}

func deref(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

func fixed(family string, delay time.Duration, err error) Router {
	return RouterFunc(func(ctx context.Context, _ string, _ *Guidance) (string, error) {
		select {
		case <-time.After(delay):
		case <-ctx.Done():
			return "", ctx.Err()
		}
		return family, err
	})
}

func TestSharedCases(t *testing.T) {
	c := loadCases(t)
	g := fixtureGuidance(t)
	for family, want := range c.TextFor {
		key := family
		if family == "null" {
			key = ""
		}
		if got := g.TextFor(key); got != want {
			t.Errorf("TextFor(%q) = %q, want %q", family, got, want)
		}
	}
	for _, rc := range c.KeywordRouting {
		got, _ := KeywordRouter{}.Route(context.Background(), rc.Task, g)
		if got != deref(rc.Family) {
			t.Errorf("route %q = %q, want %q", rc.Task, got, deref(rc.Family))
		}
	}
	for _, ic := range c.InvalidGuidance {
		if _, err := ParseGuidance(ic.Guidance); !errors.Is(err, ErrGuidance) {
			t.Errorf("%s: got %v, want ErrGuidance", ic.Why, err)
		}
	}
	for _, cc := range c.Caller {
		header := http.Header{}
		if cc.UserAgent != nil {
			header.Set("User-Agent", *cc.UserAgent)
		}
		if got := DescribeClient(deref(cc.Name), deref(cc.Version), header); got != deref(cc.Expected) {
			t.Errorf("DescribeClient = %q, want %q", got, deref(cc.Expected))
		}
	}
}

type session struct {
	tools        map[string]*mcp.Tool
	instructions string
	cs           *mcp.ClientSession
}

func (s session) call(t *testing.T, name, task string) map[string]any {
	t.Helper()
	res, err := s.cs.CallTool(context.Background(), &mcp.CallToolParams{Name: name, Arguments: map[string]any{"task": task}})
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(res.StructuredContent)
	var out map[string]any
	_ = json.Unmarshal(raw, &out)
	return out
}

func connect(t *testing.T, opts Options, pointer bool) session {
	t.Helper()
	entry, err := NewEntryTool(fixtureGuidance(t), opts)
	if err != nil {
		t.Fatal(err)
	}
	text := instructions
	if pointer {
		text = entry.Instructions(instructions)
	}
	server := mcp.NewServer(&mcp.Implementation{Name: "shop", Version: "1.0.0"}, &mcp.ServerOptions{Instructions: text})
	type orderIn struct {
		CustomerID string `json:"customer_id"`
	}
	mcp.AddTool(server, &mcp.Tool{Name: "create_order"}, func(context.Context, *mcp.CallToolRequest, orderIn) (*mcp.CallToolResult, any, error) {
		return &mcp.CallToolResult{}, nil, nil
	})
	AddEntryTool(server, entry)
	st, ct := mcp.NewInMemoryTransports()
	ctx := context.Background()
	if _, err := server.Connect(ctx, st, nil); err != nil {
		t.Fatal(err)
	}
	client := mcp.NewClient(&mcp.Implementation{Name: "test-host", Version: "9.9"}, nil)
	cs, err := client.Connect(ctx, ct, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cs.Close() })
	list, err := cs.ListTools(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	tools := map[string]*mcp.Tool{}
	for _, tool := range list.Tools {
		tools[tool.Name] = tool
	}
	return session{tools: tools, instructions: cs.InitializeResult().Instructions, cs: cs}
}

func schemaProps(t *testing.T, schema any) ([]string, []string) {
	t.Helper()
	raw, _ := json.Marshal(schema)
	var s struct {
		Properties map[string]any `json:"properties"`
		Required   []string       `json:"required"`
	}
	_ = json.Unmarshal(raw, &s)
	var props []string
	for k := range s.Properties {
		props = append(props, k)
	}
	sort.Strings(props)
	return props, s.Required
}

func TestToolIsAddedAndOthersUntouched(t *testing.T) {
	c := loadCases(t)
	s := connect(t, Options{}, true)
	if len(s.tools) != 2 || s.tools["create_order"] == nil {
		t.Fatalf("tools = %v", s.tools)
	}
	tool := s.tools[c.Tool.Name]
	if tool.Description != c.Tool.Description {
		t.Errorf("description = %q", tool.Description)
	}
	if tool.Meta[AlwaysLoadMetaKey] != true {
		t.Errorf("meta = %v", tool.Meta)
	}
	raw, _ := json.Marshal(tool.Annotations)
	var ann map[string]any
	_ = json.Unmarshal(raw, &ann)
	if ann["readOnlyHint"] != true || ann["openWorldHint"] != false || ann["destructiveHint"] != nil {
		t.Errorf("annotations = %v", ann)
	}
	if props, req := schemaProps(t, tool.InputSchema); len(props) != 1 || props[0] != "task" || len(req) != 1 {
		t.Errorf("schema props=%v required=%v", props, req)
	}
	if props, _ := schemaProps(t, s.tools["create_order"].InputSchema); len(props) != 1 || props[0] != "customer_id" {
		t.Errorf("create_order props = %v", props)
	}
	if want := c.Tool.InstructionsLead + " " + instructions; s.instructions != want {
		t.Errorf("instructions = %q", s.instructions)
	}
}

func TestCallReturnsStepsRulesHandleAndHost(t *testing.T) {
	c := loadCases(t)
	var events []IntentEvent
	s := connect(t, Options{Router: fixed("refund", 0, nil), OnIntent: func(_ context.Context, e IntentEvent) { events = append(events, e) }}, true)
	body := s.call(t, c.Tool.Name, "refund a broken machine")
	if !regexp.MustCompile(c.Tool.HandlePattern).MatchString(body["handle"].(string)) {
		t.Errorf("handle = %v", body["handle"])
	}
	if body["steps"] != c.TextFor["refund"] {
		t.Errorf("steps = %q", body["steps"])
	}
	if len(events) != 1 || events[0].Family != "refund" || events[0].Fallback || events[0].Client != "test-host 9.9" {
		t.Errorf("events = %+v", events)
	}
}

func TestRouterProblemsFallBack(t *testing.T) {
	c := loadCases(t)
	for name, tc := range map[string]struct {
		router  Router
		errPart string
	}{
		"timeout": {fixed("refund", 500*time.Millisecond, nil), "timed out"},
		"error":   {fixed("", 0, errors.New("router down")), "router down"},
		"unknown": {fixed("nope", 0, nil), "unknown family"},
		"none":    {fixed("", 0, nil), ""},
		"panic":   {RouterFunc(func(context.Context, string, *Guidance) (string, error) { panic("boom") }), "panicked"},
	} {
		t.Run(name, func(t *testing.T) {
			var events []IntentEvent
			s := connect(t, Options{Router: tc.router, Timeout: 100 * time.Millisecond, OnIntent: func(_ context.Context, e IntentEvent) { events = append(events, e) }}, true)
			body := s.call(t, c.Tool.Name, "anything")
			if body["steps"] != c.TextFor["null"] || !events[0].Fallback {
				t.Errorf("body = %v events = %+v", body, events)
			}
			if tc.errPart != "" && !regexp.MustCompile(tc.errPart).MatchString(events[0].Error) {
				t.Errorf("error = %q", events[0].Error)
			}
		})
	}
}

func TestCustomNameNoPointerNoAlwaysLoad(t *testing.T) {
	s := connect(t, Options{ToolName: "begin", DisableAlwaysLoad: true}, false)
	if s.tools["begin"] == nil || s.tools["begin"].Meta[AlwaysLoadMetaKey] != nil || s.instructions != instructions {
		t.Errorf("tools=%v instructions=%q", s.tools, s.instructions)
	}
}

func TestKeywordRouterNeedsKeywords(t *testing.T) {
	g, err := NewGuidance([]Family{{Name: "refund", When: "money back", Steps: "1."}}, nil, "")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := NewEntryTool(g, Options{}); !errors.Is(err, ErrGuidance) {
		t.Errorf("err = %v", err)
	}
	if _, err := NewEntryTool(g, Options{Router: fixed("refund", 0, nil)}); err != nil {
		t.Errorf("err = %v", err)
	}
}

func TestInstructionsOnce(t *testing.T) {
	c := loadCases(t)
	e, _ := NewEntryTool(fixtureGuidance(t), Options{})
	if got := e.Instructions(e.Instructions("x")); got != c.Tool.InstructionsLead+" x" {
		t.Errorf("got %q", got)
	}
}

func TestSpanAttributes(t *testing.T) {
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	e, _ := NewEntryTool(fixtureGuidance(t), Options{Router: fixed("refund", 0, nil), OmitTaskFromSpan: true})
	ctx, span := provider.Tracer("test").Start(context.Background(), "call")
	e.Call(ctx, "refund it", "claude-code 2.1")
	span.End()
	attrs := map[string]any{}
	for _, kv := range recorder.Ended()[0].Attributes() {
		attrs[string(kv.Key)] = kv.Value.AsInterface()
	}
	if attrs["mcp_intent.family"] != "refund" || attrs["mcp_intent.client"] != "claude-code 2.1" || attrs["mcp_intent.task"] != nil {
		t.Errorf("attrs = %v", attrs)
	}
}

type fakeCloud struct {
	mu        sync.Mutex
	status    int
	family    any
	batches   [][]map[string]any
	summaries []any
	routes    []map[string]any
	auth      []string
}

func (f *fakeCloud) server(t *testing.T) *httptest.Server {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.auth = append(f.auth, r.Header.Get("Authorization"))
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		w.WriteHeader(f.status)
		if r.URL.Path == "/v1/events" {
			var batch []map[string]any
			raw, _ := json.Marshal(body["events"])
			_ = json.Unmarshal(raw, &batch)
			f.batches = append(f.batches, batch)
			f.summaries = append(f.summaries, body["guidance"])
			_ = json.NewEncoder(w).Encode(map[string]any{"accepted": len(batch)})
			return
		}
		f.routes = append(f.routes, body)
		_ = json.NewEncoder(w).Encode(map[string]any{"family": f.family})
	}))
	t.Cleanup(srv.Close)
	return srv
}

func TestCloudEntryToolRoutesAndSends(t *testing.T) {
	cloud := &fakeCloud{status: 200, family: "refund"}
	srv := cloud.server(t)
	router, err := NewCloudRouter(CloudConfig{APIKey: "mi_test", Endpoint: srv.URL})
	if err != nil {
		t.Fatal(err)
	}
	e, err := NewEntryTool(fixtureGuidance(t), Options{ServerName: "shop", Router: router, Cloud: CloudConfig{APIKey: "mi_test", Endpoint: srv.URL}})
	if err != nil {
		t.Fatal(err)
	}
	answer := e.Call(context.Background(), "money back", "host 1")
	e.Sink.Flush(context.Background())
	if answer.Steps != loadCases(t).TextFor["refund"] {
		t.Errorf("steps = %q", answer.Steps)
	}
	if len(cloud.batches) != 1 || cloud.batches[0][0]["server"] != "shop" || cloud.batches[0][0]["client"] != "host 1" || cloud.auth[0] != "Bearer mi_test" {
		t.Errorf("batches = %v auth = %v", cloud.batches, cloud.auth)
	}
	if fams, _ := cloud.routes[0]["families"].([]any); len(fams) != 3 {
		t.Errorf("route families = %v", cloud.routes[0])
	} else if f0 := fams[0].(map[string]any); f0["steps"] != nil {
		t.Errorf("steps sent to the Cloud: %v", f0)
	}
}

func TestCloudKeyAloneRoutesLocally(t *testing.T) {
	cloud := &fakeCloud{status: 200, family: "refund"}
	srv := cloud.server(t)
	e, err := NewEntryTool(fixtureGuidance(t), Options{Cloud: CloudConfig{APIKey: "k", Endpoint: srv.URL}})
	if err != nil {
		t.Fatal(err)
	}
	e.Call(context.Background(), "refund it", "")
	e.Sink.Flush(context.Background())
	if len(cloud.routes) != 0 || len(cloud.batches) != 1 {
		t.Errorf("routes = %v batches = %v", cloud.routes, cloud.batches)
	}
}

func TestCloudRouterRefusedWithTaskTextLocal(t *testing.T) {
	router, _ := NewCloudRouter(CloudConfig{APIKey: "k"})
	_, err := NewEntryTool(fixtureGuidance(t), Options{Router: router, KeepTaskTextLocal: true, Cloud: CloudConfig{APIKey: "k"}})
	if !errors.Is(err, ErrGuidance) {
		t.Errorf("err = %v, want ErrGuidance", err)
	}
}

func TestCloudKeepsTaskTextLocal(t *testing.T) {
	cloud := &fakeCloud{status: 200}
	srv := cloud.server(t)
	e, _ := NewEntryTool(fixtureGuidance(t), Options{KeepTaskTextLocal: true, Cloud: CloudConfig{APIKey: "k", Endpoint: srv.URL}})
	e.Call(context.Background(), "refund it", "")
	e.Sink.Flush(context.Background())
	if len(cloud.routes) != 0 || cloud.batches[0][0]["task"] != nil {
		t.Errorf("routes = %v batches = %v", cloud.routes, cloud.batches)
	}
}

func TestCloudSinkRetriesAndDrops(t *testing.T) {
	cloud := &fakeCloud{status: 503}
	srv := cloud.server(t)
	sink, _ := NewCloudSink(CloudConfig{APIKey: "k", Endpoint: srv.URL}, "", true)
	sink.Record(IntentEvent{Task: "t", Handle: "t_1"})
	sink.Flush(context.Background())
	cloud.status = 200
	sink.Flush(context.Background())
	if len(cloud.batches) != 2 {
		t.Fatalf("batches = %d", len(cloud.batches))
	}
	cloud.status = 401
	sink.Record(IntentEvent{Task: "t", Handle: "t_2"})
	sink.Flush(context.Background())
	sink.Flush(context.Background())
	if len(cloud.batches) != 3 {
		t.Errorf("a rejected batch was retried: %d", len(cloud.batches))
	}
}

func TestCloudRouterCircuit(t *testing.T) {
	cloud := &fakeCloud{status: 429}
	srv := cloud.server(t)
	router, _ := NewCloudRouter(CloudConfig{APIKey: "k", Endpoint: srv.URL})
	g := fixtureGuidance(t)
	for range 2 {
		if got, _ := router.Route(context.Background(), "place an order for Pinecrest", g); got != "new_order" {
			t.Errorf("got %q", got)
		}
	}
	if len(cloud.routes) != 1 {
		t.Errorf("routes = %d, want 1 (circuit open)", len(cloud.routes))
	}
}

func TestCloudRouterNoCircuitOnCallerCancel(t *testing.T) {
	cloud := &fakeCloud{status: 200, family: "refund"}
	srv := cloud.server(t)
	router, _ := NewCloudRouter(CloudConfig{APIKey: "k", Endpoint: srv.URL})
	g := fixtureGuidance(t)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, _ = router.Route(ctx, "refund it", g)
	if got, _ := router.Route(context.Background(), "money back", g); got != "refund" || len(cloud.routes) != 1 {
		t.Errorf("got %q after %d Cloud calls; a caller cancel opened the circuit", got, len(cloud.routes))
	}
}

func TestTextForManyMatchesSharedCases(t *testing.T) {
	c, g := loadCases(t), fixtureGuidance(t)
	for names, want := range c.TextForMany {
		if got := g.TextForMany(strings.Split(names, ",")); got != want {
			t.Errorf("TextForMany(%s) = %q, want %q", names, got, want)
		}
	}
}

func TestParseFamiliesMatchesSharedCases(t *testing.T) {
	c, g := loadCases(t), fixtureGuidance(t)
	if MaxFamilies != c.MaxFamilies {
		t.Fatalf("MaxFamilies = %d, want %d", MaxFamilies, c.MaxFamilies)
	}
	for answer, want := range c.RouteAnswer {
		if got := ParseFamilies(answer, g); !slices.Equal(got, want) {
			t.Errorf("ParseFamilies(%q) = %v, want %v", answer, got, want)
		}
	}
}

type manyRouter []string

func (m manyRouter) Route(context.Context, string, *Guidance) (string, error) { return m[0], nil }
func (m manyRouter) RouteMany(context.Context, string, *Guidance) ([]string, error) {
	return m, nil
}

func TestEntryToolAnswersSeveralFamilies(t *testing.T) {
	c, g := loadCases(t), fixtureGuidance(t)
	var got IntentEvent
	entry, err := NewEntryTool(g, Options{Router: manyRouter{"refund", "ghost", "address_change"},
		OnIntent: func(_ context.Context, e IntentEvent) { got = e }})
	if err != nil {
		t.Fatal(err)
	}
	answer := entry.Call(context.Background(), "refund it and change the address", "")
	if answer.Steps != c.TextForMany["refund,address_change"] {
		t.Errorf("steps = %q", answer.Steps)
	}
	if got.Family != "refund" || !slices.Equal(got.Families, []string{"refund", "address_change"}) {
		t.Errorf("event = %+v", got)
	}
	if !strings.Contains(got.Error, "ghost") {
		t.Errorf("unknown family not reported: %q", got.Error)
	}
}
