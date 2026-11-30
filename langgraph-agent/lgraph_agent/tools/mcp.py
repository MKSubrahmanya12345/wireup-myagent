"""Auto-connecting WireUp MCP client.

Uses Streamable HTTP with bearer auth, discovers every advertised tool, and
wraps each one as a LangChain tool named `wireup_<name>` (OpenCode convention).
"""

from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from typing import Any

import httpx
from langchain_core.tools import StructuredTool, ToolException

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
        self._bound_sessions: set[str] = set()
        self._watcher: asyncio.Task | None = None
        # Set by the app once the runtime exists. The tool list (and therefore
        # the compiled graph) is a snapshot, so a late MCP connection must ask
        # the runtime to rebuild, otherwise wireup_* tools never appear.
        self.on_connected: Any = None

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

    async def bind_session(self, session_id: str, email: str, label: str = "") -> bool:
        """Persist the signed-in user behind an agent conversation.

        The backend resolves MCP tenants from saved conversations, not from the
        shared service token. Binding once here makes every later tool call
        tenant-bound without asking the model to pass an identity.
        """
        if not session_id or not email:
            return False
        if session_id in self._bound_sessions:
            return True
        base = self.settings.mcp_url.rstrip('/')
        if base.endswith('/http'):
            base = base[:-len('/http')]
        bind_url = f"{base}/bind-session"
        headers = {"content-type": "application/json"}
        if self.settings.mcp_token:
            headers["authorization"] = f"Bearer {self.settings.mcp_token}"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    bind_url,
                    headers=headers,
                    json={"session_id": session_id, "email": email, "label": label},
                )
                response.raise_for_status()
        except Exception as exc:
            self.last_error = f"session bind failed: {type(exc).__name__}: {exc}"
            await self.ctx.event("mcp_error", error=self.last_error)
            return False
        self._bound_sessions.add(session_id)
        return True

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Call MCP with the active conversation in `_meta`.

        The backend maps `_meta.sessionID` to the saved conversation's owner.
        Without it, production rejects workspace tools as unbound.
        """
        session = self._session
        if session is None:
            raise RuntimeError("WireUp MCP is not connected")
        session_id = self.ctx.session_id
        meta = {"sessionID": session_id} if session_id else None
        result = await session.call_tool(name, arguments, meta=meta)
        texts = [
            str(item.text)
            for item in (getattr(result, "content", None) or [])
            if getattr(item, "type", "") == "text"
        ]
        text = "\n".join(texts)
        if not text:
            payload = result.model_dump() if hasattr(result, "model_dump") else result
            text = _tool_text(payload)
        if result.isError:
            raise ToolException(text or "WireUp MCP tool failed")
        return text

    def _wrap(self, original: StructuredTool) -> StructuredTool:
        name = original.name if original.name.startswith("wireup_") else f"wireup_{original.name}"
        short = original.name.removeprefix("wireup_")

        async def invoke(**kwargs: Any) -> str:
            ctx = self.ctx
            ctx.permissions.require(f"wireup_{short}", "*")
            if short not in READ_ONLY:
                async with ctx.circuit_lock:
                    return await self._call_tool(original.name, kwargs)
            return await self._call_tool(original.name, kwargs)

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
                    if self.on_connected is not None:
                        try:
                            await self.on_connected()
                        except Exception as exc:
                            self.last_error = f"refresh: {type(exc).__name__}: {exc}"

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
