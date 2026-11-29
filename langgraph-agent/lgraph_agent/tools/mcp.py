"""Auto-connecting WireUp MCP client.

Uses Streamable HTTP with bearer auth, discovers every advertised tool, and
wraps each one as a LangChain tool named `wireup_<name>` (OpenCode convention).
"""

from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from typing import Any

from langchain_core.tools import StructuredTool

from ..config import Settings
from .context import ToolContext, as_text


def _tool_text(value: Any) -> str:
    """Unwrap MCP content blocks into the text the model actually needs."""
    if isinstance(value, list) and all(isinstance(item, dict) for item in value):
        texts = [str(item.get("text", "")) for item in value if item.get("type") == "text"]
        if texts:
            return "\n".join(texts)
    return as_text(value)

READ_ONLY = frozenset({
    "status", "list_projects", "read_project", "search_components",
    "search_example_requirements", "get_example_reference", "search_libraries",
    "list_libraries", "validate_circuit", "analyze_preflight", "generate_bom",
    "read_firmware", "read_compiler_errors", "read_simulation_results",
    "read_instruments", "list_software_files", "read_software_file",
    "read_software_diagnostics", "analyze_software_contract", "calculator",
})


class MCPManager:
    def __init__(self, settings: Settings, ctx: ToolContext) -> None:
        self.settings = settings
        self.ctx = ctx
        self.tools: list[StructuredTool] = []
        self.connected = False
        self.last_error = ""
        self.server_info: dict[str, Any] = {}
        self._stack: AsyncExitStack | None = None
        self._session: Any = None
        self._lock = asyncio.Lock()
        self._watcher: asyncio.Task | None = None

    async def connect(self) -> bool:
        async with self._lock:
            await self._close_locked()
            try:
                from mcp import ClientSession
                from mcp.client.streamable_http import streamablehttp_client
                from langchain_mcp_adapters.tools import load_mcp_tools
            except ImportError as exc:
                self.last_error = f"MCP dependencies missing: {exc}"
                return False

            headers = {"Accept": "application/json, text/event-stream"}
            if self.settings.mcp_token:
                headers["Authorization"] = f"Bearer {self.settings.mcp_token}"
            url = self.settings.mcp_url
            stack = AsyncExitStack()
            try:
                transport = await stack.enter_async_context(
                    streamablehttp_client(url, headers=headers)
                )
                read, write, _get_session_id = transport
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                advertised = await load_mcp_tools(session)
                self.tools = [self._wrap(tool) for tool in advertised]
                self._stack, self._session = stack, session
                self.connected = True
                self.last_error = ""
                self.server_info = {
                    "url": url,
                    "transport": "streamable-http",
                    "tool_count": len(self.tools),
                    "tools": [tool.name for tool in self.tools],
                }
                await self.ctx.event("mcp_connected", **self.server_info)
                return True
            except (Exception, asyncio.CancelledError) as exc:
                # anyio's task group cancels `session.initialize()` when the
                # backend is unreachable. In Python 3.11 CancelledError is not
                # an Exception, so a plain `except Exception` let it escape and
                # killed the whole agent before it could serve /health.
                try:
                    await stack.aclose()
                except BaseException:
                    # A half-open anyio cancel scope can complain while being
                    # cleaned up; it must not mask the original connect error.
                    pass
                self.connected = False
                self.tools = []
                self.last_error = f"{type(exc).__name__}: {exc}"
                await self.ctx.event("mcp_error", error=self.last_error)
                return False

    def _wrap(self, original: StructuredTool) -> StructuredTool:
        name = original.name if original.name.startswith("wireup_") else f"wireup_{original.name}"
        short = original.name.removeprefix("wireup_")

        async def invoke(**kwargs: Any) -> str:
            ctx = self.ctx
            ctx.permissions.require(f"wireup_{short}", "*")
            if short not in READ_ONLY:
                async with ctx.circuit_lock:
                    result = await original.ainvoke(kwargs)
            else:
                result = await original.ainvoke(kwargs)
            return _tool_text(result)

        return StructuredTool.from_function(
            coroutine=invoke,
            name=name,
            description=original.description or f"WireUp MCP tool {short}",
            args_schema=original.args_schema,
        )

    async def start_watcher(self, interval: int = 30) -> None:
        if self._watcher and not self._watcher.done():
            return
        self._watcher = asyncio.create_task(self._watch(interval))

    async def _watch(self, interval: int) -> None:
        while True:
            await asyncio.sleep(max(5, interval))
            if not self.connected:
                restored = await self.connect()
                if restored:
                    await self.ctx.event("mcp_reconnected", tool_count=len(self.tools))

    async def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "error": self.last_error or None,
            **self.server_info,
        }

    async def close(self) -> None:
        if self._watcher:
            self._watcher.cancel()
        async with self._lock:
            await self._close_locked()

    async def _close_locked(self) -> None:
        self.tools = []
        self.connected = False
        stack, self._stack = self._stack, None
        self._session = None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:
                pass
