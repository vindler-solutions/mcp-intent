"""The shop server on the official MCP Python SDK (`MCPServer`), sharing the shop guidance file.

Run: uv run python examples/sdk/server.py   (needs `mcp-intent[mcp]`)
"""

from pathlib import Path

from mcp.server.mcpserver import MCPServer

from mcp_intent import Guidance, add_entry_tool, entry_instructions

GUIDANCE = Path(__file__).parent.parent / "shop" / "guidance.yaml"
ORDERS = {"1011": {"customer": "C-1", "date": "2026-08-14", "lines": {"filters": 8}}}

mcp = MCPServer("shop", instructions=entry_instructions("Shop back office: customers, orders."))


@mcp.tool()
def get_order(order_id: str) -> dict[str, object]:
    """Get an order with its date and lines."""
    return ORDERS[order_id]


add_entry_tool(mcp, Guidance.from_yaml(GUIDANCE))

if __name__ == "__main__":
    mcp.run()
