"""Session runtime: streaming, checkpoints, subagents, and OpenAI-style history."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Awaitable

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from .config import Settings
from .graph import build_graph
from .prompt import system_prompt
from .providers import build_model
from .skills import advertised, discover
from .tools.context import ToolContext, truncate
from .tools.registry import ToolRegistry

EventSink = Callable[[dict[str, Any]], Awaitable[None]]


def _blocks(value: Any) -> str:
    """Extract visible text from model content blocks, dropping protocol noise.

    Bedrock Converse streams content as blocks such as
    ``[{"type": "text", "text": "...", "index": 0}]`` plus ``tool_use`` and
    ``tool_result`` blocks. Dumping that raw structure into token events made the
    dock show JSON instead of prose.
    """
    parts: list[str] = []
    if isinstance(value, str):
        parts.append(value)
    elif isinstance(value, list):
        for block in value:
            if isinstance(block, str):
                parts.append(block)
                continue
            if isinstance(block, dict):
                kind = str(block.get("type", ""))
                if kind in {"tool_use", "tool_result", "thinking", "redacted_thinking"}:
                    continue
                text = block.get("text", block.get("content", ""))
                if isinstance(text, str) and text:
                    parts.append(text)
                elif isinstance(text, list):
                    parts.append(_blocks(text))
            elif hasattr(block, "text"):
                text = getattr(block, "text")
                if isinstance(text, str) and text:
                    parts.append(text)
    elif hasattr(value, "text"):
        text = getattr(value, "text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _content(message: Any) -> str:
    value = getattr(message, "content", "")
    if isinstance(value, str):
        text = value
        stripped = text.strip()
        if stripped.startswith(("[", "{")) and '"type"' in stripped:
            try:
                return _blocks(json.loads(stripped))
            except (TypeError, ValueError):
                pass
        return text
    return _blocks(value)


@dataclass
class Session:
    id: str
    title: str = "New session"
    agent: str = "build"
    project_id: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    task: asyncio.Task | None = None
    created: float = field(default_factory=time.time)
    question: asyncio.Future | None = None

    def add(self, role: str, content: str) -> None:
        self.messages.append({"role": role, "content": content})


class AgentRuntime:
    def __init__(
        self,
        settings: Settings,
        ctx: ToolContext,
        registry: ToolRegistry,
        model: Any,
    ) -> None:
        self.settings = settings
        self.ctx = ctx
        self.registry = registry
        self.model = model
        self.sessions: dict[str, Session] = {}
        self.skills = discover(settings)
        self.graphs: dict[str, Any] = {}
        self._sinks: dict[str, EventSink] = {}
        self._lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()

    async def initialize(self) -> None:
        self.ctx.skills = self.skills
        self.ctx.question_handler = self._ask
        self.ctx.subagent_runner = self._subagent
        self.ctx.emit = self._emit
        self._build_graphs()

    def _build_graphs(self) -> None:
        self.graphs = {
            agent: build_graph(
                self.model,
                self.registry.for_agent(agent),
                max_steps=self.settings.max_steps,
            )
            for agent in ("build", "plan", "explore", "general", "verify")
        }

    async def refresh(self) -> None:
        """Rebuild the tool list and compiled graphs.

        The graph binds its tools at compile time, so a WireUp MCP connection
        that arrives after startup (the backend boots in parallel) would
        otherwise never be visible: the agent kept the empty 23-tool snapshot
        and told the model the wireup_* tools did not exist.
        """
        async with self._refresh_lock:
            await self.registry.rebuild()
            self.skills = discover(self.settings)
            self.ctx.skills = self.skills
            self._build_graphs()

    async def _ensure_tools(self) -> None:
        """Make a late/recovered MCP connection usable on the next turn."""
        mcp = self.registry.mcp
        if not mcp.connected:
            timeout = float(os.getenv("MCP_CONNECT_TIMEOUT_S", "10"))
            try:
                await asyncio.wait_for(mcp.connect(), timeout=timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        if mcp.connected and not any(
            tool.name.startswith("wireup_") for tool in self.registry.tools
        ):
            await self.refresh()

    async def _emit(self, event: dict[str, Any]) -> None:
        sinks = list(self._sinks.values())
        for sink in sinks:
            try:
                await sink(event)
            except Exception:
                pass

    def register_sink(self, session_id: str, sink: EventSink) -> None:
        self._sinks[session_id] = sink

    def unregister_sink(self, session_id: str) -> None:
        self._sinks.pop(session_id, None)

    def create_session(self, session_id: str | None = None, agent: str = "build",
                      project_id: str | None = None) -> Session:
        session_id = session_id or uuid.uuid4().hex
        session = Session(id=session_id, agent=agent, project_id=project_id)
        self.sessions[session_id] = session
        return session

    async def system_prompt(self, session: Session) -> str:
        tools = self.registry.for_agent(session.agent)
        mcp_names = {tool.name for tool in self.registry.mcp.tools}
        return system_prompt(
            workspace=str(self.ctx.workspace),
            session_id=session.id,
            agent_id=session.agent,
            tools=tools,
            mcp_names=mcp_names,
            skills=advertised(self.skills),
            instructions=[
                "Two tool sets only: native tools write code; wireup_* tools do hardware only.",
                "Never write code with a WireUp tool.",
                "Refresh revision before every WireUp mutation; serialize circuit mutations.",
                "On an explicit board request (e.g. 'add an esp32') with no board selected, set ESP32-S3 immediately unless another board was named; do not stop to ask which one.",
                "Adding or changing a board or component is a single WireUp MCP call "
                "(wireup_set_board / wireup_add_component). Call it directly — do not "
                "delegate it to a subagent, inspect the filesystem, or load a skill for it.",
                "If wireup_status reports a currentProject, that is the project open in the "
                "canvas. Edit it with wireup_set_board / wireup_add_component; never call "
                "wireup_create_project while a project is open.",
            ] + ([
                f"Active WireUp project_id: {session.project_id}. Use it directly; do not search for projects.",
            ] if getattr(session, 'project_id', None) else []),
            mcp_connected=self.registry.mcp.connected,
            project_id=getattr(session, 'project_id', None),
        )

    async def run(
        self,
        session_id: str,
        text: str,
        on_event: EventSink | None = None,
        agent: str | None = None,
        project_id: str | None = None,
    ) -> str:
        session = self.sessions.get(session_id) or self.create_session(session_id)
        if agent:
            session.agent = agent
        if project_id:
            session.project_id = project_id
        if on_event:
            self.register_sink(session_id, on_event)
        existing = session.task
        if existing and not existing.done():
            existing.cancel()
        await self._ensure_tools()
        session.add("user", text)
        # MCP tool calls need the active conversation ID to resolve their tenant.
        # A ContextVar is copied into the turn's task and its children, so
        # concurrent chats cannot borrow another session's workspace.
        session_token = self.ctx.bind_session(session.id)
        task = asyncio.create_task(self._run_task(session, text))
        session.task = task
        try:
            return await task
        finally:
            self.ctx.unbind_session(session_token)
            if on_event:
                self.unregister_sink(session_id)

    async def _run_task(self, session: Session, text: str) -> str:
        graph = self.graphs.get(session.agent, self.graphs["build"])
        config = {
            "configurable": {"thread_id": session.id},
            "recursion_limit": self.settings.recursion_limit,
        }
        first_turn = len([
            message for message in session.messages if message["role"] == "user"
        ]) == 1
        messages: list[Any] = []
        if first_turn:
            messages.append(SystemMessage(content=await self.system_prompt(session)))
        messages.append(HumanMessage(content=text))
        state: dict[str, Any] = {"messages": messages, "step": 0}

        answer = ""
        started = time.monotonic()
        try:
            async for event in graph.astream_events(state, config=config, version="v2"):
                kind = event.get("event")
                if kind == "on_chat_model_stream":
                    chunk = event.get("data", {}).get("chunk")
                    delta = _content(chunk) if chunk is not None else ""
                    if delta:
                        answer += delta
                        await self._emit({"type": "token", "text": delta, "session_id": session.id})
                elif kind == "on_chat_model_end":
                    usage = getattr(event.get("data", {}).get("output"), "usage_metadata", None)
                    if usage:
                        await self._emit({"type": "usage", "usage": usage, "session_id": session.id})
                elif kind in {"on_chain_error", "on_llm_error"}:
                    error = str(event.get("data", {}).get("error", "unknown error"))
                    answer += f"\n[error] {error}"
                    await self._emit({"type": "error", "error": error, "session_id": session.id})
            await asyncio.sleep(0)  # let trailing tool_end events flush
        except asyncio.CancelledError:
            await self._emit({"type": "cancelled", "session_id": session.id})
            raise
        except Exception as exc:
            answer += f"\n[error] {type(exc).__name__}: {exc}"
            await self._emit({"type": "error", "error": str(exc), "session_id": session.id})

        # Providers that do not stream still produce a final AIMessage in state.
        if not answer:
            try:
                snapshot = await graph.aget_state(config)
                messages = (snapshot.values or {}).get("messages") or []
                last = next((item for item in reversed(messages) if isinstance(item, AIMessage)), None)
                if last is not None:
                    answer = _content(last)
            except Exception:
                pass

        answer = answer.strip() or "(no text output)"
        session.add("assistant", answer)
        await self._emit({
            "type": "done",
            "session_id": session.id,
            "text": truncate(answer, self.settings.tool_output_chars),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        })
        return answer

    async def cancel(self, session_id: str) -> str:
        session = self.sessions.get(session_id)
        if not session or not session.task or session.task.done():
            return f"No active run for {session_id}"
        session.task.cancel()
        return f"Cancelled {session_id}"

    async def answer_question(self, session_id: str, answer: str) -> str:
        session = self.sessions.get(session_id)
        if not session or session.question is None or session.question.done():
            return "No pending question"
        session.question.set_result(answer)
        return "Answer delivered"

    async def _ask(self, questions: Any) -> str:
        # The runtime emits `question` from the tool before calling this handler.
        session = next(
            (item for item in self.sessions.values() if item.question is None),
            None,
        )
        if session is None:
            return "No interactive user is available. Choose the best option and continue."
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        session.question = future
        timeout = float(os.getenv("QUESTION_TIMEOUT_S", "20"))
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return "No answer received. Choose the best option and continue."
        finally:
            session.question = None

    async def _subagent(
        self, agent: str, description: str, prompt: str, session_id: str | None = None
    ) -> dict[str, Any]:
        child_id = session_id or f"sub-{uuid.uuid4().hex[:12]}"
        child = self.create_session(child_id, agent)
        tools = self.registry.for_agent(agent, is_subagent=True)
        graph = build_graph(self.model, tools, max_steps=min(self.settings.max_steps, 20))
        await self._emit({
            "type": "subagent_start",
            "sessionID": child_id,
            "agent": agent,
            "description": description,
        })
        system = system_prompt(
            workspace=str(self.ctx.workspace),
            session_id=child_id,
            agent_id=agent,
            tools=tools,
            mcp_names={tool.name for tool in self.registry.mcp.tools},
            skills=advertised(self.skills),
            instructions=[f"Task: {description}. Report findings concisely."],
            mcp_connected=self.registry.mcp.connected,
            project_id=getattr(session, 'project_id', None),
        )
        config = {"configurable": {"thread_id": child_id}}
        report = ""
        try:
            async for event in graph.astream_events(
                {"messages": [SystemMessage(content=system), HumanMessage(content=prompt)], "step": 0},
                config=config,
                version="v2",
            ):
                if event.get("event") == "on_chat_model_stream":
                    chunk = event.get("data", {}).get("chunk")
                    if chunk is not None:
                        report += _content(chunk)
        except Exception as exc:
            report = f"Subagent failed: {type(exc).__name__}: {exc}"
        report = report.strip() or "(no report)"
        self.sessions[child_id].add("assistant", report)
        await self._emit({
            "type": "subagent_end",
            "sessionID": child_id,
            "agent": agent,
            "report": truncate(report, 8000),
        })
        return {"sessionID": child_id, "status": "idle", "report": report}

    async def openai_completion(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Run an OpenAI Chat Completions request through the agent graph."""
        session_id = str(payload.get("user") or uuid.uuid4().hex)
        session = self.sessions.get(session_id) or self.create_session(session_id)
        incoming = payload.get("messages") or []
        prompt = ""
        for item in reversed(incoming):
            if item.get("role") == "user":
                prompt = str(item.get("content", ""))
                break
        if not prompt:
            prompt = "Continue."
        answer = await self.run(session_id, prompt)
        yield {"role": "assistant", "content": answer}
