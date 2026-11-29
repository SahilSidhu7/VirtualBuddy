"""VirtualBuddy's own MCP servers, one process per area.

    python -m vb.servers files          from a checkout
    VirtualBuddy.exe --mcp files        from the installed app

Each server is a list of skill modules served by `vb.mcpserver`. They are
registered with the core automatically (`vb.mcp.builtin()`), and they are
ordinary MCP servers, so Claude Desktop or Cursor can use them too:

    {"command": "C:/.../VirtualBuddy.exe", "args": ["--mcp", "files"]}

Splitting by area rather than one server for everything: a slow call (a
research run, a full disk scan) only blocks its own server, and one area
crashing does not take the others with it.
"""
from __future__ import annotations

SERVERS: dict[str, list[str]] = {
    "files": ["vb.servers.filework", "vb.servers.pcgraph"],
    "system": ["vb.servers.procs", "vb.servers.apps"],
    "web": ["vb.servers.websearch", "vb.servers.browsing"],
    "automation": ["vb.servers.agenda", "vb.servers.todo"],
    "library": ["vb.servers.library"],
}


def main(name: str) -> int:
    from vb import mcpserver
    if name not in SERVERS:
        import sys
        print(f"No server called {name}. Have: {', '.join(SERVERS)}",
              file=sys.stderr)
        return 2
    return mcpserver.serve(name, SERVERS[name])
