"""Test-only MCP server used to exercise a real call timeout and cleanup."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer


server = MCPServer("miniagent-slow-test", log_level="ERROR")
pid_file = os.environ.get("MINIAGENT_SLOW_PID_FILE")
if pid_file:
    Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")


@server.tool(name="slow_echo", description="Sleep for the requested duration before returning.")
async def slow_echo(delay: float = 5.0, value: str = "x") -> dict[str, object]:
    await asyncio.sleep(delay)
    return {"value": value, "slept": delay}


if __name__ == "__main__":
    server.run(transport="stdio")
