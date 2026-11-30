"""Tool registry: native tools + auto-discovered MCP tools with OpenCode semantics."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from langchain_core.tools import StructuredTool

from ..config import Settings
from .context import ToolContext, truncate
from .execute import build_execute_tool
from .files import build_file_tools
from .interaction import build_interaction_tools
from .mcp import MCPManager
from .shell import build_shell_tools
from .web import build_web_tools


class ToolRegistry:
    def __init__(self, settings: Settings, ctx: ToolContext, mcp: MCPManager) -> None:
        self.settings = settings
        self.ctx = ctx
        self.mcp = mcp
        self.tools: list[StructuredTool] = []
        self.by_name: dict[str, StructuredTool] = {}

    async def build(self) -> list[StructuredTool]:
        base: list[StructuredTool] = []
        base += build_file_tools(self.ctx)
        base += build_shell_tools(self.ctx)
        base += build_web_tools(self.ctx)
        base += build_interaction_tools(self.ctx)
        base += self.mcp.tools

        wrapped: dict[str, StructuredTool] = {}
        for tool in base:
            wrapped[tool.name] = self._wrap(tool)

        if self.settings.codemode:
            for tool in self.mcp.tools:
                wrapped.pop(tool.name, None)
            execute = build_execute_tool(self.ctx, wrapped)[0]
            wrapped[execute.name] = self._wrap(execute)

        self.tools = list(wrapped.values())
        self.by_name = wrapped
        return self.tools

    def _wrap(self, tool: StructuredTool) -> StructuredTool:
        name = tool.name

        async def invoke(**kwargs: Any) -> str:
            await self.ctx.event("tool_start", name=name, args=truncate(json.dumps(kwargs, default=str), 2000))
            await asyncio.sleep(0)  # Yield to let the event flush to the SSE stream
            try:
                result = await tool.ainvoke(kwargs)
                text = getattr(result, "content", result) if hasattr(result, "content") else result
                text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
                self.ctx.failures.pop(name, None)
            except Exception as exc:
                text = f"ETOOL {type(exc).__name__}: {exc}"
                self.ctx.failures[name] = self.ctx.failures.get(name, 0) + 1
            limit = _repeat_limit()
            if self.ctx.failures.get(name, 0) >= limit:
                text += (f"\n\nAGENT ABORT: {name} failed {limit} identical times. "
                         "Stop retrying and report the blocker.")
                self.ctx.failures.pop(name, None)
            await self.ctx.event("tool_end", name=name, ok=not text.startswith("ETOOL"),
                                 result=truncate(text, 4000))
            await asyncio.sleep(0)  # Yield to let the event flush to the SSE stream
            return text

        return StructuredTool.from_function(
            coroutine=invoke,
            name=name,
            description=tool.description or "",
            args_schema=tool.args_schema,
        )

    def for_agent(self, agent_id: str, is_subagent: bool = False) -> list[StructuredTool]:
        """Scope tools the way OpenCode agent modes do."""
        from ..prompt import DEFAULT_AGENTS

        agent = DEFAULT_AGENTS.get(agent_id, DEFAULT_AGENTS["build"])
        tools = list(self.tools)
        if agent.get("readonly"):
            tools = [
                tool for tool in tools
                if tool.name not in {
                    "write", "edit", "patch", "todo", "todo_write",
                    "session_move", "worktree_create", "worktree_remove",
                }
                and not tool.name.startswith("wireup_")
                or tool.name in _READ_ONLY_MCP
            ]
        if is_subagent and agent_id != "verify":
            tools = [tool for tool in tools if tool.name not in {"subagent", "task"}]
        if agent_id == "explore":
            tools = [
                tool for tool in tools
                if tool.name in {"read", "glob", "grep", "list_directory", "webfetch", "websearch",
                                 "skill", "task_output", "execute"}
                or tool.name in _READ_ONLY_MCP
            ]
        if agent_id == "verify":
            tools = [
                tool for tool in tools
                if tool.name in {"read", "glob", "grep", "list_directory", "shell", "task_output"}
                or tool.name.startswith("wireup_")
            ]
        return tools

    def names(self) -> list[str]:
        return sorted(tool.name for tool in self.tools)

    async def rebuild(self) -> list[StructuredTool]:
        return await self.build()


_READ_ONLY_MCP = frozenset({
    "wireup_status", "wireup_list_projects", "wireup_read_project",
    "wireup_search_components", "wireup_search_example_requirements",
    "wireup_get_example_reference", "wireup_search_libraries", "wireup_list_libraries",
    "wireup_validate_circuit", "wireup_analyze_preflight", "wireup_generate_bom",
    "wireup_read_firmware", "wireup_read_compiler_errors", "wireup_read_simulation_results",
    "wireup_read_instruments", "wireup_list_software_files", "wireup_read_software_file",
    "wireup_read_software_diagnostics", "wireup_analyze_software_contract", "wireup_calculator",
})


def _repeat_limit() -> int:
    raw = os.getenv("AGENT_REPEAT_FAILURE_LIMIT", "10").strip()
    try:
        return min(max(1, int(raw)), 15)
    except ValueError:
        return 10
