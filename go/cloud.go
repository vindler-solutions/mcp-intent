package mcpintent

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"slices"
	"strings"
	"sync"
	"time"
)

// Environment variables read when no key or endpoint is given.
const (
	APIKeyEnv   = "MCP_INTENT_API_KEY"
	EndpointEnv = "MCP_INTENT_ENDPOINT"
)

const (
	defaultEndpoint   = "https://app.mcp-intent.com"
	flushInterval     = 2 * time.Second // how long an event may wait before it is sent
	maxBatch          = 200             // events per request; the Cloud accepts up to 500
	maxQueue          = 10_000          // events held while the Cloud is unreachable
	sendTimeout       = 5 * time.Second
	routeTimeout      = 2500 * time.Millisecond // inside the entry tool's own timeout (3 s)
	connectTimeout    = time.Second             // an unreachable Cloud fails fast
	circuitOpen       = time.Minute             // after a repeating failure, route locally this long
	rateLimitPause    = 10 * time.Minute        // after a daily-limit answer, hold events this long
	maxTaskChars      = 1_000
	errorBodyMaxBytes = 200
)

// Statuses that will repeat if retried at once; a 502 is one-off.
var circuitStatuses = map[int]bool{401: true, 403: true, 429: true, 503: true}

func resolveKey(key string) string {
	if key != "" {
		return key
	}
	return os.Getenv(APIKeyEnv)
}

func resolveEndpoint(endpoint string) string {
	if endpoint == "" {
		endpoint = os.Getenv(EndpointEnv)
	}
	if endpoint == "" {
		endpoint = defaultEndpoint
	}
	return strings.TrimRight(endpoint, "/")
}

func truncate(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n])
}

// CloudConfig configures the Cloud clients. Zero values use the environment and defaults.
type CloudConfig struct {
	APIKey     string
	Endpoint   string
	HTTPClient *http.Client
	Logger     *slog.Logger
}

func (c CloudConfig) resolve() (CloudConfig, error) {
	c.APIKey = resolveKey(c.APIKey)
	if c.APIKey == "" {
		return c, fmt.Errorf("mcpintent: the Cloud needs an API key: set APIKey or %s", APIKeyEnv)
	}
	c.Endpoint = resolveEndpoint(c.Endpoint)
	if c.HTTPClient == nil {
		transport := http.DefaultTransport.(*http.Transport).Clone()
		transport.DialContext = (&net.Dialer{Timeout: connectTimeout}).DialContext
		c.HTTPClient = &http.Client{Transport: transport}
	}
	if c.Logger == nil {
		c.Logger = slog.Default()
	}
	return c, nil
}

func (c CloudConfig) post(ctx context.Context, path string, body any, timeout time.Duration) (*http.Response, error) {
	payload, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.Endpoint+path, bytes.NewReader(payload))
	if err != nil {
		cancel()
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+c.APIKey)
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.HTTPClient.Do(req)
	if err != nil {
		cancel()
		return nil, err
	}
	resp.Body = cancelOnClose{resp.Body, cancel}
	return resp, nil
}

type cancelOnClose struct {
	io.ReadCloser
	cancel context.CancelFunc
}

func (c cancelOnClose) Close() error {
	defer c.cancel()
	return c.ReadCloser.Close()
}

type wireSignals struct {
	SID    *string `json:"sid"`
	Trace  *string `json:"trace"`
	Caller *string `json:"caller"`
}

func wireSignalsOf(s Signals) wireSignals {
	return wireSignals{SID: optional(s.SID), Trace: optional(s.Trace), Caller: optional(s.Caller)}
}

type wireEvent struct {
	Kind      string   `json:"kind"`
	TS        string   `json:"ts"`
	Server    *string  `json:"server"`
	Task      *string  `json:"task"`
	Family    *string  `json:"family"`
	Families  []string `json:"families"`
	Handle    string   `json:"handle"`
	LatencyMS int64    `json:"latency_ms"`
	Fallback  bool     `json:"fallback"`
	Error     *string  `json:"error"`
	Client    *string  `json:"client"`
	wireSignals
}

// wireCall is one tool call: name and timing, never the arguments or the result.
type wireCall struct {
	Kind      string  `json:"kind"`
	TS        string  `json:"ts"`
	Tool      string  `json:"tool"`
	LatencyMS int64   `json:"latency_ms"`
	Error     *string `json:"error"`
	Client    *string `json:"client"`
	Server    *string `json:"server"`
	wireSignals
}

// wireList marks a tool listing, which hosts send when a conversation starts.
type wireList struct {
	Kind   string  `json:"kind"`
	TS     string  `json:"ts"`
	Client *string `json:"client"`
	Server *string `json:"server"`
	wireSignals
}

func optional(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}

// CloudSink batches intent events and posts them to the Cloud in the background. A Cloud
// failure is logged and never reaches the agent.
type CloudSink struct {
	cfg          CloudConfig
	serverName   string
	sendTaskText bool

	// guidance maps each family to the tool names in its steps; sent once, with the first
	// accepted batch.
	guidance    map[string][]string
	summarySent bool

	mu          sync.Mutex
	queue       []any
	pausedUntil time.Time
	dropped     int
	running     bool
	wake        chan struct{}
}

// NewCloudSink builds a sink. sendTaskText false keeps task sentences on your side.
func NewCloudSink(cfg CloudConfig, serverName string, sendTaskText bool) (*CloudSink, error) {
	resolved, err := cfg.resolve()
	if err != nil {
		return nil, err
	}
	return &CloudSink{cfg: resolved, serverName: serverName, sendTaskText: sendTaskText,
		wake: make(chan struct{}, 1)}, nil
}

// Record queues one event and makes sure the background sender runs.
func (s *CloudSink) Record(e IntentEvent) {
	w := wireEvent{
		Kind: "intent", TS: now(), Server: optional(s.serverName),
		Family: optional(e.Family), Families: e.Families, Handle: e.Handle, LatencyMS: e.LatencyMS, Fallback: e.Fallback,
		Error: optional(e.Error), Client: optional(e.Client),
		wireSignals: wireSignalsOf(Signals{SID: e.SID, Trace: e.Trace, Caller: e.Caller}),
	}
	if s.sendTaskText {
		task := truncate(e.Task, maxTaskChars)
		w.Task = &task
	}
	s.enqueue(w)
}

// RecordCall queues one tool-call record: name, timing, host and hashed session signals.
func (s *CloudSink) RecordCall(tool string, latencyMS int64, failed bool, client string, sig Signals) {
	var errText *string
	if failed {
		errText = optional("error")
	}
	s.enqueue(wireCall{Kind: "call", TS: now(), Tool: tool, LatencyMS: latencyMS, Error: errText,
		Client: optional(client), Server: optional(s.serverName), wireSignals: wireSignalsOf(sig)})
}

// RecordList queues a marker that the host listed tools.
func (s *CloudSink) RecordList(client string, sig Signals) {
	s.enqueue(wireList{Kind: "list", TS: now(), Client: optional(client), Server: optional(s.serverName),
		wireSignals: wireSignalsOf(sig)})
}

func now() string { return time.Now().UTC().Format(time.RFC3339Nano) }

func (s *CloudSink) enqueue(w any) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.queue) >= maxQueue {
		s.dropped++
		if s.dropped == 1 || s.dropped%1000 == 0 {
			s.cfg.Logger.Error("mcp-intent cloud queue full", "dropped", s.dropped)
		}
		return
	}
	s.queue = append(s.queue, w)
	if !s.running {
		s.running = true
		go s.run()
	}
	if len(s.queue) >= maxBatch {
		select {
		case s.wake <- struct{}{}:
		default:
		}
	}
}

func (s *CloudSink) run() {
	timer := time.NewTimer(flushInterval)
	defer timer.Stop()
	for {
		select {
		case <-timer.C:
		case <-s.wake:
		}
		s.Flush(context.Background())
		s.mu.Lock()
		if len(s.queue) == 0 {
			s.running = false
			s.mu.Unlock()
			return
		}
		s.mu.Unlock()
		timer.Reset(flushInterval)
	}
}

// Flush sends what is queued now, stopping at the first batch kept for retry. For tests and
// clean shutdowns.
func (s *CloudSink) Flush(ctx context.Context) {
	for {
		s.mu.Lock()
		if len(s.queue) == 0 || time.Now().Before(s.pausedUntil) {
			s.mu.Unlock()
			return
		}
		n := min(len(s.queue), maxBatch)
		batch := append([]any(nil), s.queue[:n]...)
		s.queue = s.queue[n:]
		s.mu.Unlock()
		if !s.send(ctx, batch) {
			return
		}
	}
}

// send posts one batch; false means it was put back for retry.
func (s *CloudSink) send(ctx context.Context, batch []any) bool {
	keep := func() {
		s.mu.Lock()
		s.queue = append(batch, s.queue...)
		s.mu.Unlock()
	}
	body := map[string]any{"events": batch}
	s.mu.Lock()
	if s.guidance != nil && !s.summarySent {
		body["guidance"] = s.guidance
	}
	s.mu.Unlock()
	resp, err := s.cfg.post(ctx, "/v1/events", body, sendTimeout)
	if err != nil {
		s.cfg.Logger.Error("mcp-intent cloud unreachable, events kept for retry", "events", len(batch), "err", err)
		keep()
		return false
	}
	defer resp.Body.Close()
	switch {
	case resp.StatusCode == http.StatusTooManyRequests:
		s.mu.Lock()
		s.pausedUntil = time.Now().Add(rateLimitPause)
		s.mu.Unlock()
		s.cfg.Logger.Error("mcp-intent cloud daily limit reached, events held", "events", len(batch))
		keep()
		return false
	case resp.StatusCode >= 500:
		s.cfg.Logger.Error("mcp-intent cloud error, events kept for retry", "status", resp.StatusCode, "events", len(batch))
		keep()
		return false
	case resp.StatusCode >= 400:
		// A 4xx will not succeed on retry (bad key, malformed batch): drop it loudly.
		body, _ := io.ReadAll(io.LimitReader(resp.Body, errorBodyMaxBytes))
		s.cfg.Logger.Error("mcp-intent cloud rejected events", "status", resp.StatusCode, "events", len(batch), "body", string(body))
	default:
		s.mu.Lock()
		s.summarySent = true
		s.mu.Unlock()
	}
	return true
}

// CloudRouter routes the stated task on the Cloud, so the server needs no model key. It sends
// the task and the families' names, descriptions and keywords; steps and rules stay on the
// server. On failure the keyword router answers; after a repeating failure the Cloud is skipped
// for a minute.
type CloudRouter struct {
	cfg       CloudConfig
	mu        sync.Mutex
	skipUntil time.Time
}

// NewCloudRouter builds a Cloud router.
func NewCloudRouter(cfg CloudConfig) (*CloudRouter, error) {
	resolved, err := cfg.resolve()
	if err != nil {
		return nil, err
	}
	return &CloudRouter{cfg: resolved}, nil
}

type routeFamily struct {
	Name     string   `json:"name"`
	When     string   `json:"when"`
	Keywords []string `json:"keywords"`
}

// Route implements Router.
// Route returns the first family RouteMany picks, for callers that want one.
func (r *CloudRouter) Route(ctx context.Context, task string, g *Guidance) (string, error) {
	fs, err := r.RouteMany(ctx, task, g)
	if err != nil || len(fs) == 0 {
		return "", err
	}
	return fs[0], nil
}

// RouteMany asks the Cloud for the families the task needs, in order (usually one).
func (r *CloudRouter) RouteMany(ctx context.Context, task string, g *Guidance) ([]string, error) {
	r.mu.Lock()
	skip := time.Now().Before(r.skipUntil)
	r.mu.Unlock()
	if skip {
		return keywordMany(ctx, task, g)
	}
	families := make([]routeFamily, len(g.Families))
	for i, f := range g.Families {
		families[i] = routeFamily{Name: f.Name, When: f.When, Keywords: append([]string{}, f.Keywords...)}
	}
	names, status, err := r.ask(ctx, task, families)
	if err != nil {
		// A cancelled or expired caller context says nothing about the Cloud: no circuit.
		if (status == 0 && ctx.Err() == nil) || circuitStatuses[status] {
			r.mu.Lock()
			r.skipUntil = time.Now().Add(circuitOpen)
			r.mu.Unlock()
		}
		r.cfg.Logger.Error("mcp-intent cloud routing failed, keyword routing answered", "status", status, "err", err)
		return keywordMany(ctx, task, g)
	}
	known := []string{}
	for _, n := range names {
		if g.Has(n) && !slices.Contains(known, n) && len(known) < MaxFamilies {
			known = append(known, n)
		}
	}
	return known, nil
}

func keywordMany(ctx context.Context, task string, g *Guidance) ([]string, error) {
	f, err := KeywordRouter{}.Route(ctx, task, g)
	if err != nil || f == "" {
		return []string{}, err
	}
	return []string{f}, nil
}

func (r *CloudRouter) ask(ctx context.Context, task string, families []routeFamily) ([]string, int, error) {
	body := map[string]any{"task": truncate(task, maxTaskChars), "families": families}
	resp, err := r.cfg.post(ctx, "/v1/route", body, routeTimeout)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	var answer struct {
		Family   *string  `json:"family"`
		Families []string `json:"families"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&answer); err != nil {
		return nil, resp.StatusCode, errors.Join(errors.New("bad routing answer"), err)
	}
	if answer.Families != nil {
		return answer.Families, resp.StatusCode, nil
	}
	if answer.Family == nil { // a Cloud from before multi-family routing sends `family` only
		return []string{}, resp.StatusCode, nil
	}
	return []string{*answer.Family}, resp.StatusCode, nil
}
