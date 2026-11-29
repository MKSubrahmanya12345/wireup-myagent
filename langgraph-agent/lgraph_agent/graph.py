"""LangGraph agent loop: model -> tools -> model, with OpenCode-style step limits."""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.checkpoint.memory import InMemorySaver

from .providers import bind_tools


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    step: int



def build_graph(
    model: BaseChatModel,
    tools: list[Any],
    *,
    max_steps: int = 40,
    checkpointer: Any = None,
) -> Any:
    """Compile a ReAct-style graph. The caller streams with `astream_events`."""
    bound = bind_tools(model, tools) if tools else model
    tool_node = ToolNode(tools) if tools else None

    async def call_model(state: AgentState) -> dict[str, Any]:
        step = int(state.get("step", 0)) + 1
        messages = list(state["messages"])
        if step > max_steps:
            messages.append(
                HumanMessage(content=(
                    f"You have used {max_steps} steps. Do not call more tools. "
                    "Summarise what was done and what remains."
                ))
            )
            response = await model.ainvoke(messages)
            return {"messages": [response], "step": step}
        response = await bound.ainvoke(messages)
        if step >= max_steps and isinstance(response, AIMessage) and response.tool_calls:
            response = AIMessage(content=(
                "Step limit reached. I am stopping tool use and summarising the work so far."
            ))
        return {"messages": [response], "step": step}

    def route(state: AgentState) -> str:
        last = state["messages"][-1]
        if isinstance(last, AIMessage) and last.tool_calls and tool_node is not None:
            return "tools"
        return END

    builder = StateGraph(AgentState)
    builder.add_node("agent", call_model)
    if tool_node is not None:
        builder.add_node("tools", tool_node)
        builder.add_conditional_edges("agent", route, {"tools": "tools", END: END})
        builder.add_edge("tools", "agent")
    else:
        builder.add_edge("agent", END)
    builder.set_entry_point("agent")
    return builder.compile(checkpointer=checkpointer or InMemorySaver())


def initial_messages(system: str, user: str) -> list[AnyMessage]:
    return [SystemMessage(content=system), HumanMessage(content=user)]
