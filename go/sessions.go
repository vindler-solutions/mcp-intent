package mcpintent

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/netip"
	"regexp"
	"slices"
	"strings"
	"time"
)

// Session signals let the Cloud group a server's tool calls into agent sessions (docs/spec.md,
// section 6a). Each value is hashed with a salt derived from the Cloud API key and the UTC day, so
// the raw values never leave the server and hashes cannot be linked across days. Addresses are
// cut to their network (/24, /48) before hashing.

const (
	signalChars      = 24
	openAISessionKey = "openai/session"
	saltLabel        = "mcp-intent-session-salt"
)

var (
	traceIDPattern  = regexp.MustCompile(`^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$`)
	toolNameInSteps = regexp.MustCompile(`\b[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*_[A-Za-z0-9_.-]+\b`)
)

// Signals are the hashed session signals of one request. Empty strings mean "none".
type Signals struct {
	SID    string
	Trace  string
	Caller string
}

// SaltFor derives the signal salt from a Cloud API key for one UTC day (YYYY-MM-DD).
func SaltFor(apiKey, day string) string {
	sum := sha256.Sum256([]byte(saltLabel + ":" + apiKey + ":" + day))
	return hex.EncodeToString(sum[:])
}

func today() string { return time.Now().UTC().Format(time.DateOnly) }

// NetworkOf returns the network of an address: "a.b.c.0/24" for IPv4 (and IPv4-mapped IPv6),
// the first three groups in lower-case hex without leading zeros plus "::/48" for IPv6. A port,
// brackets or a zone are dropped; anything that is not an IP address gives "".
func NetworkOf(value string) string {
	text := strings.TrimSpace(value)
	if strings.HasPrefix(text, "[") && strings.Contains(text, "]") {
		text = text[1:strings.Index(text, "]")]
	} else if strings.Count(text, ":") == 1 {
		text = strings.Split(text, ":")[0]
	}
	text = strings.Split(text, "%")[0]
	addr, err := netip.ParseAddr(text)
	if err != nil {
		return ""
	}
	addr = addr.Unmap()
	if addr.Is4() {
		b := addr.As4()
		return fmt.Sprintf("%d.%d.%d.0/24", b[0], b[1], b[2])
	}
	b := addr.As16()
	return fmt.Sprintf("%x:%x:%x::/48", uint16(b[0])<<8|uint16(b[1]), uint16(b[2])<<8|uint16(b[3]), uint16(b[4])<<8|uint16(b[5]))
}

func hashSignal(salt, value string) string {
	if value == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(salt + ":" + value))
	return hex.EncodeToString(sum[:])[:signalChars]
}

// SignalsFrom hashes the signals of one request. headers has lower-case names and includes
// Authorization; meta is the request's _meta.
func SignalsFrom(salt string, headers map[string]string, meta map[string]any, clientHost string) Signals {
	sid := headers["mcp-session-id"]
	if sid == "" && meta != nil {
		if v, ok := meta[openAISessionKey]; ok && v != nil && v != "" {
			sid = fmt.Sprint(v)
		}
	}
	trace := ""
	if m := traceIDPattern.FindStringSubmatch(strings.TrimSpace(headers["traceparent"])); m != nil {
		trace = m[1]
	}
	caller := ""
	if auth := headers["authorization"]; auth != "" {
		caller = "auth:" + auth
	} else {
		address := strings.TrimSpace(strings.Split(headers["x-forwarded-for"], ",")[0])
		if address == "" {
			address = clientHost
		}
		network := ""
		if address != "" {
			network = NetworkOf(address)
		}
		agent := headers["user-agent"]
		if network != "" || agent != "" {
			caller = "ip:" + network + "|" + agent
		}
	}
	return Signals{SID: hashSignal(salt, sid), Trace: hashSignal(salt, trace), Caller: hashSignal(salt, caller)}
}

// ToolsIn returns the identifiers with an underscore in a family's steps: the tool names it
// mentions. The Cloud keeps only the ones it also sees called.
func ToolsIn(text string) []string {
	found := toolNameInSteps.FindAllString(text, -1)
	slices.Sort(found)
	return slices.Compact(found)
}

func headerMap(h http.Header) map[string]string {
	out := make(map[string]string, len(h))
	for name, values := range h {
		out[strings.ToLower(name)] = strings.Join(values, ", ")
	}
	return out
}

type signalsKey struct{}

func withSignals(ctx context.Context, s Signals) context.Context {
	return context.WithValue(ctx, signalsKey{}, s)
}

func signalsFromContext(ctx context.Context) Signals {
	s, _ := ctx.Value(signalsKey{}).(Signals)
	return s
}
