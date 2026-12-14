"""Expose the whole hub as an MCP server, so any MCP client (Claude Desktop, IDEs, other agents) can use
ONE tool, `ask_hub`, instead of wiring every app separately.   Run: python mcp_bridge.py
Requires the official SDK (`pip install mcp`). NOT exercised in the author's sandbox (SDK not installed there)."""
import json

from orchestrator import Hub

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:                                   # newer SDK layout used in the original project
    from mcp.server.mcpserver import MCPServer as FastMCP

hub = Hub()
server = FastMCP("MCPConnect")


def _brief(r):
    keep = {k: r.get(k) for k in ("status", "message", "reasons", "suggestion", "missing", "receipt", "trip_id")}
    if r.get("options"):
        keep["options"] = [{k: o.get(k) for k in ("provider", "vehicle", "item", "fare", "total", "pickup_eta_min", "rating", "tags", "action_id", "signature")} for o in r["options"][:5]]
    return keep


@server.tool()
def ask_hub(prompt: str) -> str:
    """Plan a task across all connected apps (cab, food, calendar, maps). Returns options; NOTHING is booked yet."""
    return json.dumps(_brief(hub.handle_prompt(prompt)), default=str)


@server.tool()
def confirm_action(action_id: str, signature: str) -> str:
    """Execute ONE option from ask_hub. Only call this after the human has explicitly approved it."""
    return json.dumps(_brief(hub.confirm_action(action_id, signature)), default=str)


if __name__ == "__main__":
    server.run()
