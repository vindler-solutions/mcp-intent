"""A small shop server with the entry tool. Run: uv run python examples/shop/server.py"""

from pathlib import Path

from fastmcp import FastMCP

from mcp_intent import Guidance, IntentEvent, add_entry_tool

ORDERS = {"1011": {"customer": "C-1", "date": "2026-08-14", "lines": {"filters": 8}}}
CUSTOMERS = {"C-1": {"name": "Pinecrest Cafe", "address": "Truckee CA"}}

mcp = FastMCP("shop", instructions="Shop back office: customers, orders, refunds.")


@mcp.tool
def get_order(order_id: str) -> dict[str, object]:
    """Get an order with its date and lines."""
    return ORDERS[order_id]


@mcp.tool
def get_customer(customer_id: str) -> dict[str, str]:
    """Get a customer's name and address."""
    return CUSTOMERS[customer_id]


@mcp.tool
def refund_order(order_id: str, as_store_credit: bool) -> str:
    """Refund an order, in money or as store credit."""
    return f"Order {order_id} settled as {'store credit' if as_store_credit else 'a refund'}."


def log_intent(event: IntentEvent) -> None:
    print(f"intent: family={event.family} fallback={event.fallback} task={event.task!r}")


add_entry_tool(mcp, Guidance.from_yaml(Path(__file__).with_name("guidance.yaml")),
               on_intent=log_intent)  # fmt: skip

if __name__ == "__main__":
    mcp.run(transport="http", host="127.0.0.1", port=8766)
