package mcpintent

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"time"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
)

// Version is the mcp-intent release this package belongs to; one version line for all three
// packages.
const Version = "0.1.2"

// Text and defaults shared with the Python and TypeScript packages (docs/spec.md).
const (
	DefaultToolName = "start_task"
	DefaultTimeout  = 3 * time.Second
	ToolDescription = "Describe the task you are working on in one sentence. Returns the " +
		"recommended steps, tools and rules for it. Call it again whenever the user's task changes."
	TaskDescription   = "The task you are working on, in one sentence."
	AlwaysLoadMetaKey = "anthropic/alwaysLoad"
	handlePrefix      = "t_"
	handleBytes       = 6 // 12 hex characters: unique within a server's sessions, short in a transcript
	spanPrefix        = "mcp_intent."
)

// IntentEvent is one call to the entry tool, for logging and analytics. Empty strings mean
// "none" (no family on fallback, no error, unknown client).
type IntentEvent struct {
	Task   string
	Family string
	// Families is every family the task was routed to, in order; Family is the first.
	Families  []string
	Handle    string
	LatencyMS int64
	Fallback  bool
	Error     string
	// Client is the calling host: clientInfo name and version, else the User-Agent product.
	// Self-reported and unverified.
	Client string
	// SID, Trace and Caller are the hashed session signals (docs/spec.md 6a); empty without a
	// Cloud key or outside HTTP.
	SID    string
	Trace  string
	Caller string
}

// Answer is what the entry tool returns.
type Answer struct {
	Handle string `json:"handle"`
	Steps  string `json:"steps"`
}

// Options configure an EntryTool. The zero value is the default.
type Options struct {
	// Router picks the family (default KeywordRouter). Set a CloudRouter to route on the
	// mcp-intent Cloud without a model key of your own.
	Router Router
	// ToolName is the entry tool's name (default start_task).
	ToolName string
	// Timeout is how long the router gets before the fallback is returned (default 3s).
	Timeout time.Duration
	// OnIntent is called after every entry call.
	OnIntent func(context.Context, IntentEvent)
	// DisableAlwaysLoad drops the anthropic/alwaysLoad mark from the tool.
	DisableAlwaysLoad bool
	// OmitTaskFromSpan keeps the task text off the OpenTelemetry span.
	OmitTaskFromSpan bool
	// ServerName is sent with Cloud events.
	ServerName string
	// Cloud: set Cloud.APIKey (or MCP_INTENT_API_KEY) to send events to the dashboard; with no
	// Router given, routing then runs on the Cloud.
	Cloud CloudConfig
	// KeepTaskTextLocal leaves task sentences out of what is sent; routing stays local.
	KeepTaskTextLocal bool
	// DisableCallRecords stops recording tool calls and listings for the Cloud's coverage
	// numbers. With a Cloud key they are recorded by default: tool name, timing, host and hashed
	// session signals, never arguments or results.
	DisableCallRecords bool
}

// EntryTool routes a stated task to its guidance and records the intent.
type EntryTool struct {
	Guidance *Guidance
	ToolName string
	Timeout  time.Duration
	Router   Router
	Sink     *CloudSink
	meta     map[string]any
	onIntent func(context.Context, IntentEvent)
	omitTask bool
	// key derives the daily salt of the session signals; empty without a Cloud key.
	key          string
	recordsCalls bool
}

// NewEntryTool builds the entry tool. It refuses a keyword router when a family has no keywords,
// since descriptions alone route poorly (5 of 16 benchmark prompts).
func NewEntryTool(g *Guidance, opts Options) (*EntryTool, error) {
	if g == nil {
		return nil, errors.New("mcpintent: guidance is nil")
	}
	e := &EntryTool{Guidance: g, ToolName: opts.ToolName, Timeout: opts.Timeout, Router: opts.Router,
		onIntent: opts.OnIntent, omitTask: opts.OmitTaskFromSpan}
	if e.ToolName == "" {
		e.ToolName = DefaultToolName
	}
	if e.Timeout == 0 {
		e.Timeout = DefaultTimeout
	}
	if !opts.DisableAlwaysLoad {
		e.meta = map[string]any{AlwaysLoadMetaKey: true}
	}
	if resolveKey(opts.Cloud.APIKey) != "" {
		sink, err := NewCloudSink(opts.Cloud, opts.ServerName, !opts.KeepTaskTextLocal)
		if err != nil {
			return nil, err
		}
		e.Sink = sink
		e.key = resolveKey(opts.Cloud.APIKey)
		e.recordsCalls = !opts.DisableCallRecords
		summary := make(map[string][]string, len(g.Families))
		for _, f := range g.Families {
			summary[f.Name] = ToolsIn(f.Steps)
		}
		sink.guidance = summary
	}
	// Routing stays on the server unless the owner opts into the Cloud router: a Cloud outage or
	// cold start must never change how the agent's task is routed by default.
	if _, ok := e.Router.(*CloudRouter); ok && opts.KeepTaskTextLocal {
		return nil, guidanceErr("CloudRouter sends the task sentence to the Cloud, which " +
			"KeepTaskTextLocal forbids; use KeywordRouter or a model Router of your own")
	}
	if e.Router == nil {
		e.Router = KeywordRouter{}
	}
	if _, ok := e.Router.(KeywordRouter); ok {
		var bare []string
		for _, f := range g.Families {
			if len(f.Keywords) == 0 {
				bare = append(bare, f.Name)
			}
		}
		if len(bare) > 0 {
			return nil, guidanceErr("KeywordRouter needs keywords on every family; missing on %v. "+
				"Add keywords, pass a model Router, or set Router to a CloudRouter", bare)
		}
	}
	return e, nil
}

// Instructions returns server instructions with the sentence pointing at the entry tool first,
// added once. Pass it as mcp.ServerOptions.Instructions: hosts truncate instructions (Claude Code
// keeps 4,096 characters), so the pointer goes first.
func (e *EntryTool) Instructions(instructions string) string {
	lead := fmt.Sprintf("Start by calling %s with a one-sentence description of the task. It "+
		"returns the recommended steps, tools and rules for it.", e.ToolName)
	if strings.HasPrefix(instructions, lead) {
		return instructions
	}
	return strings.TrimSpace(lead + " " + instructions)
}

// Call answers one entry-tool call. It never fails for a router problem: the fallback text is
// returned and the reason is recorded on the event.
func (e *EntryTool) Call(ctx context.Context, task, client string) Answer {
	started := time.Now()
	routed, routeErr := e.route(ctx, task)
	families := []string{}
	for _, f := range routed {
		if f == "" {
			continue
		}
		if !e.Guidance.Has(f) {
			routeErr = fmt.Sprintf("router returned unknown family %q", f)
			continue
		}
		if !slices.Contains(families, f) && len(families) < MaxFamilies {
			families = append(families, f)
		}
	}
	family := ""
	if len(families) > 0 {
		family = families[0]
	}
	event := IntentEvent{Task: task, Family: family, Families: families, Handle: newHandle(),
		LatencyMS: time.Since(started).Milliseconds(), Fallback: family == "", Error: routeErr,
		Client: client}
	sig := signalsFromContext(ctx)
	event.SID, event.Trace, event.Caller = sig.SID, sig.Trace, sig.Caller
	e.recordSpan(ctx, event)
	if e.Sink != nil {
		e.Sink.Record(event)
	}
	if e.onIntent != nil {
		e.onIntent(ctx, event)
	}
	return Answer{Handle: event.Handle, Steps: e.Guidance.TextForMany(families)}
}

// salt returns today's salt for the session signals; empty without a Cloud key.
func (e *EntryTool) salt() string {
	if e.key == "" {
		return ""
	}
	return SaltFor(e.key, today())
}

// RecordsCalls reports whether tool calls and listings are recorded for coverage.
func (e *EntryTool) RecordsCalls() bool { return e.Sink != nil && e.recordsCalls }

// RecordCall records one tool call for coverage: name, timing and session signals only.
func (e *EntryTool) RecordCall(tool string, latency time.Duration, failed bool, client string, sig Signals) {
	if e.RecordsCalls() {
		e.Sink.RecordCall(tool, latency.Milliseconds(), failed, client, sig)
	}
}

// RecordList records that the host listed tools, which marks the start of a conversation.
func (e *EntryTool) RecordList(client string, sig Signals) {
	if e.RecordsCalls() {
		e.Sink.RecordList(client, sig)
	}
}

func (e *EntryTool) route(ctx context.Context, task string) (families []string, routeErr string) {
	ctx, cancel := context.WithTimeout(ctx, e.Timeout)
	defer cancel()
	type result struct {
		families []string
		err      error
	}
	done := make(chan result, 1)
	go func() {
		defer func() {
			if p := recover(); p != nil { // a router panic must not fail the agent's call
				done <- result{err: fmt.Errorf("router panicked: %v", p)}
			}
		}()
		if multi, ok := e.Router.(MultiRouter); ok {
			fs, err := multi.RouteMany(ctx, task, e.Guidance)
			done <- result{fs, err}
			return
		}
		f, err := e.Router.Route(ctx, task, e.Guidance)
		done <- result{[]string{f}, err}
	}()
	select {
	case r := <-done:
		if r.err != nil {
			return nil, r.err.Error()
		}
		return r.families, ""
	case <-ctx.Done():
		return nil, fmt.Sprintf("router timed out after %d ms", e.Timeout.Milliseconds())
	}
}

func newHandle() string {
	b := make([]byte, handleBytes)
	if _, err := rand.Read(b); err != nil {
		// crypto/rand does not fail on supported platforms; a handle is never security-bearing.
		slog.Error("mcp-intent: reading random bytes for a handle", "err", err)
	}
	return handlePrefix + hex.EncodeToString(b)
}

func (e *EntryTool) recordSpan(ctx context.Context, ev IntentEvent) {
	span := trace.SpanFromContext(ctx)
	if !span.IsRecording() {
		return
	}
	attrs := []attribute.KeyValue{
		attribute.String(spanPrefix+"family", ev.Family),
		attribute.String(spanPrefix+"families", strings.Join(ev.Families, ",")),
		attribute.String(spanPrefix+"handle", ev.Handle),
		attribute.Bool(spanPrefix+"fallback", ev.Fallback),
		attribute.Int64(spanPrefix+"latency_ms", ev.LatencyMS),
	}
	if ev.Client != "" {
		attrs = append(attrs, attribute.String(spanPrefix+"client", ev.Client))
	}
	if !e.omitTask {
		attrs = append(attrs, attribute.String(spanPrefix+"task", ev.Task))
	}
	if ev.Error != "" {
		attrs = append(attrs, attribute.String(spanPrefix+"error", ev.Error))
	}
	span.SetAttributes(attrs...)
}

// DescribeClient names the calling host from clientInfo, else from the User-Agent's first token.
func DescribeClient(name, version string, header http.Header) string {
	if name != "" {
		if version != "" {
			return name + " " + version
		}
		return name
	}
	if header == nil {
		return ""
	}
	return strings.SplitN(header.Get("User-Agent"), " ", 2)[0]
}
