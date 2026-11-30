"""OpenCode-style skill discovery and loading."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import AGENT_DIR, REPO_ROOT, Settings

FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _frontmatter(text: str) -> tuple[dict[str, Any], str]:
    match = FRONTMATTER.match(text)
    if not match:
        return {}, text
    meta: dict[str, Any] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip("'\"")
    return meta, text[match.end():]


def discover(settings: Settings) -> dict[str, dict[str, Any]]:
    roots: list[Path] = []
    for item in settings.skill_dirs:
        path = Path(item).expanduser()
        roots.append(path if path.is_absolute() else AGENT_DIR / path)
    # Only skills that ship with WireUp (or are explicitly listed in SKILL_DIRS)
    # are advertised. The agent's own global OpenCode/Claude skill directories
    # are deliberately excluded: they carry unrelated skills (e.g. `neon`,
    # `apple-design`) that a hardware agent must never pick up.
    roots += [
        REPO_ROOT / ".agents" / "skills",
        REPO_ROOT / ".opencode" / "skills",
        REPO_ROOT / ".claude" / "skills",
    ]
    found: dict[str, dict[str, Any]] = {}
    for root in roots:
        if root.is_file():
            candidates = [root]
        elif root.is_dir():
            candidates = sorted(root.rglob("SKILL.md")) + sorted(root.glob("*.md"))
        else:
            continue
        for path in candidates:
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            meta, body = _frontmatter(text)
            if meta.get("opencode/autoinvoke") == "false" or meta.get("disable-model-invocation") == "true":
                continue
            skill_id = path.parent.name if path.name == "SKILL.md" else path.stem
            found[skill_id] = {
                "id": skill_id,
                "name": meta.get("name", skill_id),
                "description": meta.get("description", ""),
                "body": body.strip(),
                "dir": str(path.parent),
                "files": [
                    str(item.relative_to(path.parent))
                    for item in sorted(path.parent.rglob("*"))
                    if item.is_file() and item != path
                ][:20],
            }
    return found


def advertised(skills: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {"id": item["id"], "name": item["name"], "description": item["description"]}
        for item in skills.values()
        if item.get("description")
    ]
