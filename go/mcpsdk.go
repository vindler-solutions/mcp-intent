package mcpintent

import (
	"context"
	"reflect"
	"strings"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type entryInput struct {
	Task string `json:"task" jsonschema:"The task you are working on, in one sentence."`
}

// AddEntryTool registers the entry tool on an official Go SDK server. Build the server with
// Instructions: entry.Instructions("...") so the pointer to the tool comes first; the SDK takes
// instructions only at construction.
func AddEntryTool(server *mcp.Server, entry *EntryTool) {
	openWorld := false
	tool := &mcp.Tool{
		Name:        entry.ToolName,
		Description: ToolDescription,
		Annotations: &mcp.ToolAnnotations{ReadOnlyHint: true, OpenWorldHint: &openWorld},
	}
	if entry.meta != nil {
		tool.Meta = mcp.Meta(entry.meta)
	}
	mcp.AddTool(server, tool, func(ctx context.Context, req *mcp.CallToolRequest, in entryInput) (*mcp.CallToolResult, Answer, error) {
		return nil, entry.Call(ctx, in.Task, caller(req)), nil
	})
	if entry.key != "" {
		server.AddReceivingMiddleware(sessionMiddleware(entry))
	}
}

// sessionMiddleware hashes the session signals of every request, hands them to the entry tool
// through the context, and records tool listings and calls for coverage.
func sessionMiddleware(entry *EntryTool) mcp.Middleware {
	return func(next mcp.MethodHandler) mcp.MethodHandler {
		return func(ctx context.Context, method string, req mcp.Request) (mcp.Result, error) {
			var headers map[string]string
			if extra := req.GetExtra(); extra != nil {
				headers = headerMap(extra.Header)
			}
			meta := metaOf(req.GetParams())
			sig := SignalsFrom(entry.salt(), headers, meta, "")
			ctx = withSignals(ctx, sig)
			started := time.Now()
			result, err := next(ctx, method, req)
			switch method {
			case "tools/list":
				if err == nil {
					entry.RecordList(requestClient(req, headers), sig)
				}
			case "tools/call":
				if call, ok := req.(*mcp.CallToolRequest); ok && call.Params != nil {
					res, _ := result.(*mcp.CallToolResult)
					failed := err != nil || (res != nil && res.IsError)
					entry.RecordCall(call.Params.Name, time.Since(started), failed, requestClient(req, headers), sig)
				}
			}
			return result, err
		}
	}
}

// metaOf reads _meta without panicking on a typed nil (a listing sent without params): GetMeta
// is promoted from an embedded value, so calling it through a nil pointer dereferences it.
func metaOf(params mcp.Params) map[string]any {
	if params == nil {
		return nil
	}
	if v := reflect.ValueOf(params); v.Kind() == reflect.Pointer && v.IsNil() {
		return nil
	}
	return params.GetMeta()
}

func requestClient(req mcp.Request, headers map[string]string) string {
	name, version := "", ""
	if r, ok := req.(interface{ ClientInfo() *mcp.Implementation }); ok {
		if info := r.ClientInfo(); info != nil {
			name, version = info.Name, info.Version
		}
	}
	if name != "" {
		return DescribeClient(name, version, nil)
	}
	agent := headers["user-agent"]
	if i := strings.IndexByte(agent, ' '); i >= 0 {
		agent = agent[:i]
	}
	return agent
}

func caller(req *mcp.CallToolRequest) string {
	name, version := "", ""
	if info := req.ClientInfo(); info != nil {
		name, version = info.Name, info.Version
	}
	if req.Extra != nil {
		return DescribeClient(name, version, req.Extra.Header)
	}
	return DescribeClient(name, version, nil)
}
