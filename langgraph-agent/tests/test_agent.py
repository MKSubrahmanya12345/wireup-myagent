"""Smoke tests for the LangGraph agent harness (no network required)."""

from __future__ import annotations

import asyncio
from typing import Any, List

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from lgraph_agent.admin import Identity
from lgraph_agent.config import Settings
from lgraph_agent.graph import build_graph
from lgraph_agent.providers import bedrock_model, bind_tools, cap_tool_schema, openai_model
from lgraph_agent.runtime import _content
from lgraph_agent.tools.context import PermissionPolicy, ToolContext
from lgraph_agent.tools.mcp import MCPManager
from lgraph_agent.tools.registry import ToolRegistry


class FakeModel(BaseChatModel):
    responses: list[Any] = []
    disable_streaming: Any = True

    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools: list[Any], **kwargs: Any) -> "FakeModel":
        return self.model_copy(deep=True)

    def _generate(
        self, messages: List[BaseMessage], stop: Any = None, *args: Any, **kwargs: Any
    ) -> ChatResult:
        item = self.responses.pop(0)
        if not isinstance(item, AIMessage):
            item = AIMessage(content=str(item))
        return ChatResult(generations=[ChatGeneration(message=item)])


def make_registry(tmp_path: Any, codemode: bool = False) -> ToolRegistry:
    settings = Settings.from_env()
    settings.workspace = tmp_path
    settings.codemode = codemode
    ctx = ToolContext(settings=settings, permissions=PermissionPolicy())
    return ToolRegistry(settings, ctx, MCPManager(settings, ctx))


def test_native_tools_and_file_loop(tmp_path: Any) -> None:
    registry = make_registry(tmp_path)
    asyncio.run(registry.build())
    names = {tool.name for tool in registry.tools}
    assert {"read", "write", "edit", "patch", "glob", "grep", "shell", "webfetch",
            "websearch", "question", "skill", "subagent"}.issubset(names)
    by = registry.by_name
    assert "Wrote" in asyncio.run(by["write"].ainvoke({"path": "a.txt", "content": "one\n"}))
    assert "one" in asyncio.run(by["read"].ainvoke({"path": "a.txt"}))
    assert "Edited" in asyncio.run(by["edit"].ainvoke({"path": "a.txt", "oldString": "one", "newString": "two"}))
    assert "two" in asyncio.run(by["grep"].ainvoke({"pattern": "two", "path": "."}))


def test_execute_is_restricted(tmp_path: Any) -> None:
    registry = make_registry(tmp_path, codemode=True)
    asyncio.run(registry.build())
    output = asyncio.run(registry.by_name["execute"].ainvoke({
        "code": "tools.write(path='b.txt', content='ok')\nresult = tools.read(path='b.txt')"
    }))
    assert "ok" in str(output)
    denied = asyncio.run(registry.by_name["execute"].ainvoke({"code": "import os"}))
    assert str(denied).startswith("ESYNTAX") or str(denied).startswith("EEXECUTE")


def test_graph_calls_tool_then_answers(tmp_path: Any) -> None:
    registry = make_registry(tmp_path)
    asyncio.run(registry.build())
    path = tmp_path / "note.txt"
    path.write_text("hello from tool\n", encoding="utf-8")
    model = FakeModel(responses=[
        AIMessage(content="", tool_calls=[{
            "name": "read", "args": {"path": "note.txt"}, "id": "call-1",
        }]),
        AIMessage(content="Read it."),
    ])
    graph = build_graph(model, registry.tools)
    result = asyncio.run(graph.ainvoke(
        {"messages": [AIMessage(content="read note.txt")], "step": 0},
        config={"configurable": {"thread_id": "test"}},
    ))
    assert result["messages"][-1].content == "Read it."
    assert any(getattr(item, "content", "").find("hello from tool") >= 0 for item in result["messages"])


def test_streaming_content_is_plain_text() -> None:
    class Chunk:
        content: Any = [
            {"type": "text", "text": "Hello ", "index": 0},
            {"type": "tool_use", "name": "wireup_status", "input": {}, "index": 1},
            {"type": "text", "text": "world", "index": 2},
        ]

    assert _content(Chunk()) == "Hello world"
    assert _content(type("C", (), {"content": '[{"type": "text", "text": "ok", "index": 0}]'})()) == "ok"


def test_chat_stream_closes_after_cancellation() -> None:
    from lgraph_agent import server

    class CancellingRuntime:
        sessions: dict[str, Any] = {}

        async def run(self, session_id: str, message: str, sink: Any, agent: Any) -> str:
            await sink({"type": "cancelled", "session_id": session_id})
            raise asyncio.CancelledError

    previous = server.agent_app.runtime
    server.agent_app.runtime = CancellingRuntime()  # type: ignore[assignment]
    try:
        identity = Identity("test-user", "test-user")
        response = asyncio.run(server._stream("stop-test", "hello", None, identity))

        async def collect() -> str:
            chunks: list[str] = []
            async for chunk in response.body_iterator:
                chunks.append(chunk)
            return "".join(chunks)

        body = asyncio.run(collect())
    finally:
        server.agent_app.runtime = previous

    assert body.count('"cancelled"') == 1
    assert body.count('"done"') == 1
    assert body.endswith('data: {"type": "done", "session_id": "stop-test", "text": ""}\n\n')


def test_bedrock_tool_schemas_are_capped(tmp_path: Any) -> None:
    class ChatBedrockConverse:
        def __init__(self) -> None:
            self.bound: list[Any] = []

        def bind_tools(self, tools: list[Any]) -> "ChatBedrockConverse":
            self.bound = tools
            return self

    schema = {
        "type": "object",
        "properties": {
            "source": {"type": "string", "minLength": 1, "maxLength": 200000},
            "nested": {"anyOf": [{"type": "string", "maxLength": 120000}, {"type": "null"}]},
        },
    }
    cleaned = cap_tool_schema(schema)
    assert cleaned["properties"]["source"]["maxLength"] == 10000
    assert cleaned["properties"]["nested"]["anyOf"][0]["maxLength"] == 10000
    assert schema["properties"]["source"]["maxLength"] == 200000

    registry = make_registry(tmp_path)
    asyncio.run(registry.build())
    tool = registry.tools[0]
    source_schema = {
        "type": "object",
        "properties": {"content": {"type": "string", "maxLength": 200000}},
    }
    source_tool = tool.model_copy(update={"args_schema": source_schema})
    model = ChatBedrockConverse()
    bind_tools(model, [source_tool])  # type: ignore[arg-type]
    assert model.bound[0].args_schema["properties"]["content"]["maxLength"] == 10000
    assert source_tool.args_schema["properties"]["content"]["maxLength"] == 200000


def test_providers_construct() -> None:
    settings = Settings.from_env()
    settings.openai_api_key = "test"
    settings.openai_base_url = "http://127.0.0.1:1/v1"
    assert type(openai_model(settings)).__name__ == "ChatOpenAI"
    settings.aws_access_key_id = "AKIAEXAMPLE"
    settings.aws_secret_access_key = "secret"
    settings.bedrock_region = "us-east-1"
    assert type(bedrock_model(settings)).__name__ == "ChatBedrockConverse"
    settings.bedrock_transport = "mantle"
    settings.bedrock_bearer_token = "token"
    assert type(bedrock_model(settings)).__name__ == "ChatOpenAI"
