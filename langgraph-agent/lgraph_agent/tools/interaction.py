"""Interaction and automation tools: todo, question, skill, subagent, sessions, worktrees."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool, tool

from .context import ToolContext, as_text, truncate


def build_interaction_tools(ctx: ToolContext) -> list[StructuredTool]:
    @tool("todo")
    def todo(todos: list[dict[str, Any]] | str) -> str:
        """Set the session todo list. Pass a JSON array or a list of {content,status} objects."""
        parsed = json.loads(todos) if isinstance(todos, str) else todos
        if not isinstance(parsed, list):
            return "ETODO: expected a list"
        ctx.todos = [
            {
                "content": str(item.get("content", item.get("title", ""))),
                "status": str(item.get("status", "pending")),
                "priority": str(item.get("priority", "medium")),
            }
            for item in parsed if isinstance(item, dict)
        ]
        return "\n".join(f"[{item['status']}] {item['content']}" for item in ctx.todos) or "(cleared)"

    @tool("todo_write")
    def todo_write(todos: list[dict[str, Any]] | str) -> str:
        """Alias of todo: set the session's todo list."""
        return todo(todos)

    @tool("question")
    async def question(questions: list[dict[str, Any]] | str) -> str:
        """Pause and ask the user one or more questions with choices. Always offers a free-form answer."""
        ctx.permissions.require("question", "*")
        parsed = json.loads(questions) if isinstance(questions, str) else questions
        await ctx.event("question", questions=parsed)
        if ctx.question_handler is None:
            return "No interactive user is available (headless). Choose the best option and continue."
        try:
            return await ctx.question_handler(parsed)
        except Exception as exc:  # a dismissed question cancels only the question
            return f"Question dismissed: {exc}"

    @tool("skill")
    def skill(id: str) -> str:
        """Load the instructions for one available skill ID into the conversation."""
        ctx.permissions.require("skill", id)
        entry = ctx.skills.get(id)
        if entry is None:
            return f"ESKILL: unknown skill {id!r}. Available: {', '.join(sorted(ctx.skills)) or '(none)'}"
        ctx.todos.append({"content": f"loaded skill {id}", "status": "done"})
        sample = "\n".join(entry.get("files", [])[:10])
        return f"{entry.get('body', '')}\n\nSkill directory: {entry.get('dir', '')}\nSupporting files:\n{sample or '(none)'}"

    @tool("subagent")
    async def subagent(
        agent: str,
        description: str,
        prompt: str,
        sessionID: str | None = None,
    ) -> str:
        """Start a child session with a configured subagent and wait for its report."""
        ctx.permissions.require("subagent", agent)
        if ctx.subagent_runner is None:
            return "ESUBAGENT: subagents are not configured"
        result = await ctx.subagent_runner(agent, description, prompt, sessionID)
        return as_text(result)

    @tool("task")
    async def task(agent: str, description: str, prompt: str, sessionID: str | None = None) -> str:
        """Alias of subagent: launch a child session with a configured agent."""
        return await subagent(agent, description, prompt, sessionID)

    @tool("session_rename")
    async def session_rename(title: str, sessionID: str | None = None) -> str:
        """Rename the current or another session."""
        ctx.session_title = title
        await ctx.event("session_renamed", title=title, sessionID=sessionID)
        return f"Renamed session to {title}"

    @tool("session_move")
    async def session_move(directory: str, sessionID: str | None = None) -> str:
        """Move the session's working directory at a safe boundary."""
        target = ctx.resolve(directory)
        if not target.is_dir():
            return f"ENOENT: {target}"
        ctx.settings.workspace = target
        await ctx.event("session_moved", directory=str(target), sessionID=sessionID)
        return f"Session workspace will be {target}"

    @tool("worktree_list")
    async def worktree_list() -> str:
        """List git worktrees for the workspace."""
        return await _git(ctx, ["worktree", "list", "--porcelain"])

    @tool("worktree_create")
    async def worktree_create(name: str) -> str:
        """Create a named git worktree and return its directory."""
        ctx.permissions.require("edit", f".git/worktrees/{name}")
        parent = ctx.workspace.parent / f"{ctx.workspace.name}-{name}"
        result = await _git(ctx, ["worktree", "add", "-b", name, str(parent), "HEAD"])
        if result.startswith("exit=0"):
            return result + f"\ndirectory: {parent}"
        return result

    @tool("worktree_remove")
    async def worktree_remove(directory: str, force: bool = False) -> str:
        """Remove a recorded git worktree. force discards uncommitted changes."""
        ctx.permissions.require("edit", directory)
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(directory)
        return await _git(ctx, args)

    return [
        todo, todo_write, question, skill, subagent, task,
        session_rename, session_move, worktree_list, worktree_create, worktree_remove,
    ]


async def _git(ctx: ToolContext, args: list[str]) -> str:
    process = await asyncio.create_subprocess_exec(
        "git", *args, cwd=str(ctx.workspace),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    text = stdout.decode(errors="replace") + stderr.decode(errors="replace")
    return f"exit={process.returncode}\n{truncate(text, ctx.settings.tool_output_chars)}"
