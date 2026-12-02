// A small shop server with the entry tool, on the official Go SDK over stdio.
// Run from the go/ directory: go run ./examples/shop
package main

import (
	"context"
	"encoding/json"
	"log"
	"os"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	mcpintent "github.com/vindler-solutions/mcp-intent/go"
)

var orders = map[string]any{"1011": map[string]any{"customer": "C-1", "date": "2026-08-14"}}

type orderIn struct {
	OrderID string `json:"order_id" jsonschema:"the order number"`
}

func main() {
	guidance, err := mcpintent.LoadGuidance("../examples/shop/guidance.yaml")
	if err != nil {
		log.Fatal(err)
	}
	entry, err := mcpintent.NewEntryTool(guidance, mcpintent.Options{
		ServerName: "shop",
		OnIntent: func(_ context.Context, e mcpintent.IntentEvent) {
			log.Printf("intent: family=%s fallback=%t task=%q", e.Family, e.Fallback, e.Task)
		},
	})
	if err != nil {
		log.Fatal(err)
	}
	server := mcp.NewServer(&mcp.Implementation{Name: "shop", Version: "1.0.0"},
		&mcp.ServerOptions{Instructions: entry.Instructions("Shop back office: customers, orders, refunds.")})
	mcp.AddTool(server, &mcp.Tool{Name: "get_order", Description: "Get an order with its date and lines."},
		func(_ context.Context, _ *mcp.CallToolRequest, in orderIn) (*mcp.CallToolResult, any, error) {
			text, _ := json.Marshal(orders[in.OrderID])
			return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: string(text)}}}, nil, nil
		})
	mcpintent.AddEntryTool(server, entry)
	log.SetOutput(os.Stderr)
	if err := server.Run(context.Background(), &mcp.StdioTransport{}); err != nil {
		log.Fatal(err)
	}
}
