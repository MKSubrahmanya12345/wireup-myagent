"""OpenCode-style system prompt assembly.

The shape mirrors OpenCode's system prompt: environment, tool policy, workflow,
agent identity, and project instructions. WireUp-specific rules are carried over
verbatim from deployment/agent-box/opencode.jsonc so behaviour matches the box.
"""

from __future__ import annotations

from typing import Any

DEFAULT_AGENTS: dict[str, dict[str, Any]] = {
    "build": {
        "description": "Default coding agent: writes code with native tools and uses WireUp MCP for hardware",
        "mode": "primary",
    },
    "plan": {
        "description": "Explores and plans without editing normal project files",
        "mode": "primary",
        "readonly": True,
    },
    "explore": {
        "description": "Fast read-only codebase search agent",
        "mode": "subagent",
        "readonly": True,
    },
    "general": {
        "description": "Research and multi-step work with broad tool access",
        "mode": "subagent",
    },
    "verify": {
        "description": "Runs WireUp compile/simulation/verification loops",
        "mode": "subagent",
    },
}


def tool_catalog(tools: list[Any], mcp_names: set[str]) -> str:
    native: list[str] = []
    wireup: list[str] = []
    for tool in tools:
        name = getattr(tool, "name", "")
        description = (getattr(tool, "description", "") or "").split("\n")[0]
        line = f"- {name}: {description}"[:300]
        (wireup if name in mcp_names or name.startswith("wireup_") else native).append(line)
    parts = ["## Tools"]
    if native:
        parts.append("### Native tools (all code and host work)")
        parts.extend(native)
    if wireup:
        parts.append("### WireUp MCP tools (hardware, simulation, verification only)")
        parts.extend(wireup)
    return "\n".join(parts)


def system_prompt(
    *, workspace: str, session_id: str, agent_id: str, tools: list[Any],
    mcp_names: set[str], skills: list[dict[str, str]], instructions: list[str],
    mcp_connected: bool, project_id: str | None = None,
) -> str:
    agent = DEFAULT_AGENTS.get(agent_id, DEFAULT_AGENTS["build"])
    readonly = bool(agent.get("readonly"))
    skill_lines = "\n".join(
        f"- {item['id']}: {item.get('description', '')}" for item in skills
    ) or "- (none)"
    extra = "\n".join(f"- {line}" for line in instructions) or "- (none)"
    mcp_state = "connected" if mcp_connected else "UNAVAILABLE — retry with wireup_status and report the failure"

    sections = [
        "You are an OpenCode-style coding agent running on a LangGraph harness.",
        "",
        "## Environment",
        f"- Session: {session_id}",
        f"- Agent: {agent_id} ({agent.get('mode', 'primary')})",
        f"- Workspace: {workspace}",
        f"- WireUp MCP: {mcp_state}",
        (f"- Active WireUp project_id: {project_id}" if project_id else "- Active WireUp project: (none)"),
        "- No approval prompts in headless mode: permissions default to allow.",
        "",
        tool_catalog(tools, mcp_names),
        "",
        "## Workflow",
        "1. Think before acting. Use read/glob/grep to understand before changing code.",
        "2. Make focused edits with edit; use write only for new files or full replacements.",
        "3. Run shell tests/compile after edits. Read the result, then fix the code yourself.",
        "4. Repeat think -> code -> test -> read -> fix until it passes. Then report concisely.",
        "5. For hardware work: refresh revision with wireup_status / wireup_read_project before",
        "   each mutation or verification, pass the fresh expected_revision, and never reuse a",
        "   revision reported by another agent. Re-read and retry on conflict.",
        "6. Call wireup_compile_firmware after any board or firmware change, before simulation.",
        "7. The MicroPython emulator must publish /wireup/state as key|value lines with",
        "   booted|true first, before it loops.",
        "",
        "## Tool boundary (strict)",
        "Two tool sets only. Native tools (read/write/edit/glob/grep/shell/web/patch/task/"
        "question/skill/execute) write ALL code into the project directory. WireUp MCP tools",
        "(wireup_*) are ONLY for board, components, wiring, compile, simulation, serial and",
        "verification. Never write code through a WireUp tool. Never use native file tools to",
        "edit WireUp project state that a MCP tool owns.",
        "",
        "## Subagents",
        "The build agent may launch explore, general and verify subagents in parallel for",
        "disjoint work. Keep circuit mutations serialized: only one agent mutates WireUp state.",
        "Every handoff must include the revision observed by the agent that performed the step.",
    ]
    if readonly:
        sections.append("This agent is READ-ONLY: do not edit or write normal project files.")
    sections += [
        "",
        "## Skills",
        "Call `skill` with an exact id to load its instructions. IDs available:",
        skill_lines,
        "",
        "## Project instructions",
        extra,
        "",
        "Keep final answers short: what changed, what was verified, and any blocker.",
    ]
    return "\n".join(sections)
