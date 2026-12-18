"""A standalone MCP server for the CRM tools. To add the tools to openclaw-ie instead:

    from openclaw_crm.tools import register
    register(mcp)            # mcp is openclaw-ie's MCPServer / FastMCP instance

Run one server per agent with ``crm serve --caller NAME`` to pin who it acts as: the registry in
crm.toml then decides its tools and data zones whatever caller a tool call claims.
"""

from __future__ import annotations

from .service import CRM
from .tools import instructions, register


def build_server(crm: CRM | None = None):
    try:
        from mcp.server.mcpserver import MCPServer as Server  # mcp 2.x
    except ImportError:  # pragma: no cover - mcp 1.x
        from mcp.server.fastmcp import FastMCP as Server
    crm = crm or CRM()
    server = Server("openclaw-crm", instructions=instructions(crm))
    register(server, crm)
    return server


def main(transport: str = "stdio", caller: str | None = None, **kwargs) -> None:
    build_server(CRM(pinned_caller=caller)).run(transport=transport, **kwargs)


if __name__ == "__main__":
    main()
