"""Shell tool with foreground capture, background tasks, and managed output."""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

from langchain_core.tools import StructuredTool, tool

from .context import ToolContext, truncate


def build_shell_tools(ctx: ToolContext) -> list[StructuredTool]:
    @tool("shell")
    async def shell(
        command: str,
        workdir: str | None = None,
        timeout: int | None = None,
        background: bool = False,
    ) -> str:
        """Execute a command in the host shell. Use workdir instead of cd.

        Args:
            command: Shell command to execute.
            workdir: Working directory, relative to the workspace or absolute.
            timeout: Timeout in milliseconds (default 120000).
            background: Return immediately and notify the session when finished.
        """
        ctx.permissions.require("shell", command)
        destination = ctx.resolve(workdir) if workdir else ctx.workspace
        if background:
            task_id = uuid.uuid4().hex[:8]
            task = asyncio.create_task(_run(command, destination, timeout or 600_000, ctx, task_id))
            ctx.background[task_id] = task

            def done(task: asyncio.Task) -> None:
                ctx.background.pop(task_id, None)
                result = task.result() if not task.cancelled() else "cancelled"
                asyncio.create_task(ctx.event("background_done", task_id=task_id, result=result))

            task.add_done_callback(done)
            return f"Background task {task_id} started. You will be notified when it finishes."
        return await _run(command, destination, timeout or ctx.settings.shell_timeout_ms, ctx)

    @tool("task_output")
    async def task_output(task_id: str | None = None) -> str:
        """Read or cancel background shell tasks. Omit task_id to list them."""
        if not task_id:
            if not ctx.background:
                return "(no background tasks)"
            return "\n".join(
                f"{key}: {'running' if not task.done() else 'done'}"
                for key, task in ctx.background.items()
            )
        task = ctx.background.get(task_id)
        if task is None:
            return f"ENOENT: task {task_id}"
        if not task.done():
            return f"Task {task_id} is still running."
        result = task.result()
        ctx.background.pop(task_id, None)
        return result

    @tool("task_cancel")
    async def task_cancel(task_id: str) -> str:
        """Cancel a running background shell task."""
        task = ctx.background.pop(task_id, None)
        if task is None:
            return f"ENOENT: task {task_id}"
        task.cancel()
        return f"Cancelled {task_id}"

    return [shell, task_output, task_cancel]


async def _run(command: str, workdir: Path, timeout_ms: int, ctx: ToolContext, task_id: str = "") -> str:
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    try:
        process = await asyncio.create_subprocess_shell(
            command,
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_ms / 1000)
    except asyncio.TimeoutError:
        return f"ETIMEDOUT: {command[:120]} exceeded {timeout_ms} ms"
    except OSError as exc:
        return f"ESHELL: {exc}"
    prefix = f"[task {task_id}] " if task_id else ""
    output = stdout.decode("utf-8", errors="replace")
    errors = stderr.decode("utf-8", errors="replace")
    result = f"{prefix}exit={process.returncode}\n{output}"
    if errors:
        result += f"\n--- stderr ---\n{errors}"
    if len(result) > ctx.settings.tool_output_chars:
        target = ctx.workspace / ".opencode-agent-output"
        target.mkdir(parents=True, exist_ok=True)
        saved = target / f"{task_id or 'shell'}-{os.getpid()}.txt"
        saved.write_text(result, encoding="utf-8")
        result = truncate(result, ctx.settings.tool_output_chars) + f"\nFull output: {saved}"
    return result
