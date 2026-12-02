// A small shop server with the entry tool, on the official SDK v1 over stdio.
// Build the package first (pnpm build), then: node --experimental-strip-types examples/shop.ts
import { fileURLToPath } from "node:url";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { Guidance, addEntryTool, entryInstructions } from "mcp-intent";
import { z } from "zod";

const ORDERS: Record<string, object> = { "1011": { customer: "C-1", date: "2026-08-14", lines: { filters: 8 } } };

const server = new McpServer(
  { name: "shop", version: "1.0.0" },
  { instructions: entryInstructions("Shop back office: customers, orders, refunds.") },
);

server.registerTool(
  "get_order",
  { description: "Get an order with its date and lines.", inputSchema: { order_id: z.string() } },
  async ({ order_id }) => ({ content: [{ type: "text", text: JSON.stringify(ORDERS[order_id] ?? null) }] }),
);

addEntryTool(server, Guidance.fromYaml(fileURLToPath(new URL("../../examples/shop/guidance.yaml", import.meta.url))), {
  serverName: "shop",
  onIntent: (e) => console.error(`intent: family=${e.family} fallback=${e.fallback} task=${JSON.stringify(e.task)}`),
});

await server.connect(new StdioServerTransport());
