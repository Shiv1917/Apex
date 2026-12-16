"""MCP client side: one connection to each tool server, calls routed by tool name."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import AsyncExitStack
from typing import Any

from mcp import Client, StdioServerParameters

SERVERS = ("erp_server", "mail_server", "review_server")
# Servers never need these; a tool process should not hold the LLM key or the owner login.
_WITHHELD = {
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "APEX_LLM_API_KEY",
    "APEX_ADMIN_DATABASE_URL",
    "APEX_API_KEY",
}


class ToolCallError(Exception):
    def __init__(self, tool: str, code: str, message: str):
        super().__init__(f"{tool}: {code}: {message}")
        self.tool, self.code, self.message = tool, code, message


class Toolbox:
    """`async with Toolbox() as tools: await tools.call("get_supplier", supplier_id="SUP-001")`"""

    def __init__(self, *, in_process: bool = False):
        self._in_process = in_process
        self._connections = AsyncExitStack()
        self._route: dict[str, Client] = {}
        self.definitions: dict[str, dict[str, Any]] = {}

    def _target(self, module: str) -> Any:
        if self._in_process:
            return __import__(f"apex.mcp_servers.{module}", fromlist=["mcp"]).mcp
        env = {k: v for k, v in os.environ.items() if k not in _WITHHELD}
        return StdioServerParameters(
            command=sys.executable, args=["-m", f"apex.mcp_servers.{module}"], env=env
        )

    async def __aenter__(self) -> Toolbox:
        try:
            for module in SERVERS:
                client = await self._connections.enter_async_context(
                    Client(self._target(module), read_timeout_seconds=60)
                )
                for tool in (await client.list_tools()).tools:
                    self._route[tool.name] = client
                    self.definitions[tool.name] = {
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": tool.input_schema,
                    }
        except BaseException:
            await self.__aexit__(*sys.exc_info())
            raise
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._connections.__aexit__(*exc)

    async def call_raw(self, tool: str, args: dict[str, Any]) -> Any:
        """The tool's JSON result, including {"error": ...} envelopes."""
        if tool not in self._route:
            return {"error": {"code": "UNKNOWN_TOOL", "message": f"No tool named {tool}"}}
        try:
            result = await self._route[tool].call_tool(tool, args)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            return {"error": {"code": "TOOL_UNAVAILABLE", "message": type(exc).__name__}}
        if result.is_error:  # rejected by the server's input schema
            return {"error": {"code": "INVALID_INPUT", "message": f"Invalid arguments for {tool}"}}
        value = result.structured_content
        return value["result"] if isinstance(value, dict) and set(value) == {"result"} else value

    async def call(self, tool: str, **args: Any) -> Any:
        value = await self.call_raw(tool, args)
        if isinstance(value, dict) and "error" in value:
            raise ToolCallError(tool, value["error"]["code"], value["error"]["message"])
        return value
