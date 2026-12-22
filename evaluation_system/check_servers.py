"""Start every MCP server of the evaluation system once and list its tools."""

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent


async def check(script: Path) -> None:
    server = StdioServerParameters(command=sys.executable, args=[str(script)])
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        print(f"  OK {script.relative_to(ROOT)}: {', '.join(tool.name for tool in tools)}")


async def main() -> None:
    scripts = sorted(ROOT.glob("*/mcp_*.py"))
    if not scripts:
        sys.exit("no MCP servers found")
    for script in scripts:
        await asyncio.wait_for(check(script), timeout=60)


if __name__ == "__main__":
    asyncio.run(main())
