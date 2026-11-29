"""Native file tools: read, write, edit, patch, glob, grep (OpenCode-compatible)."""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool, tool

from .context import ToolContext, truncate

MAX_LINES = 2000
MAX_LINE_CHARS = 2000
MAX_PAGE_BYTES = 50 * 1024


def build_file_tools(ctx: ToolContext) -> list[StructuredTool]:
    @tool("read")
    def read(path: str, offset: int = 1, limit: int = MAX_LINES) -> str:
        """Read a file with numbered lines, or list a directory (non-recursive).

        Args:
            path: File or directory path.
            offset: First line to return, 1-based.
            limit: Maximum number of lines (2000) or entries (100).
        """
        ctx.permissions.require("read", path)
        target = ctx.resolve(path)
        if not target.exists():
            return f"ENOENT: {ctx.display_path(target)}"
        if target.is_dir():
            entries = []
            for child in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
                if child.name.startswith(".") and not fnmatch.fnmatch(child.name, ".*"):
                    continue
                kind = "dir" if child.is_dir() else "file"
                entries.append(f"{kind}\t{ctx.display_path(child)}")
                if len(entries) >= min(limit, 100):
                    break
            return "\n".join(entries) or "(empty directory)"
        try:
            raw = target.read_bytes()
        except OSError as exc:
            return f"EIO: {exc}"
        suffix = target.suffix.lower()
        if suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf"}:
            return f"Binary attachment: {ctx.display_path(target)} ({len(raw)} bytes). Use a vision-capable client to view it."
        if b"\x00" in raw[:4096]:
            return f"Binary file: {ctx.display_path(target)} ({len(raw)} bytes)"
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        start = max(0, offset - 1)
        chosen = lines[start:start + min(limit, MAX_LINES)]
        rendered = "\n".join(
            f"{start + index + 1}: {line[:MAX_LINE_CHARS]}" for index, line in enumerate(chosen)
        )
        if len(rendered.encode()) > MAX_PAGE_BYTES:
            rendered = rendered[:MAX_PAGE_BYTES].decode("utf-8", errors="ignore")
        return rendered or "(empty file)"

    @tool("write")
    def write(path: str, content: str) -> str:
        """Create or completely replace a text file. Creates missing directories."""
        ctx.permissions.require("edit", path)
        target = ctx.resolve(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8", newline="") as handle:
                handle.write(content)
        except OSError as exc:
            return f"EIO: {exc}"
        return f"Wrote {len(content)} chars to {ctx.display_path(target)}"

    @tool("edit")
    def edit(path: str, oldString: str, newString: str, replaceAll: bool = False) -> str:
        """Replace exact text in an existing file. Must match once unless replaceAll."""
        ctx.permissions.require("edit", path)
        target = ctx.resolve(path)
        if not target.is_file():
            return f"ENOENT: {ctx.display_path(target)}"
        if oldString == newString:
            return "EEDIT: oldString and newString must differ"
        with target.open("r", encoding="utf-8", newline="") as handle:
            original = handle.read()
        count = original.count(oldString)
        if count == 0:
            return "EEDIT: oldString not found"
        if count > 1 and not replaceAll:
            return f"EEDIT: oldString matched {count} times; use replaceAll or more context"
        updated = original.replace(oldString, newString) if replaceAll else original.replace(oldString, newString, 1)
        with target.open("w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
        return f"Edited {ctx.display_path(target)} ({count} replacement(s))"

    @tool("patch")
    def patch(patchText: str) -> str:
        """Apply one patch with *** Add File, *** Update File, *** Move to, *** Delete File sections."""
        ctx.permissions.require("edit", "*")
        changes = _parse_patch(patchText)
        if isinstance(changes, str):
            return changes
        report: list[str] = []
        for change in changes:
            kind = change["kind"]
            target = ctx.resolve(change["path"])
            ctx.permissions.require("edit", change["path"])
            if kind == "delete":
                if target.exists():
                    target.unlink()
                report.append(f"Deleted {ctx.display_path(target)}")
                continue
            if kind == "add":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("\n".join(change["lines"]) + "\n", encoding="utf-8")
                report.append(f"Added {ctx.display_path(target)}")
                continue
            if not target.is_file():
                return f"ENOENT: {ctx.display_path(target)}"
            original = target.read_text(encoding="utf-8")
            updated = _apply_hunks(original, change["hunks"])
            if updated is None:
                return f"EPATCH: context did not match in {ctx.display_path(target)}"
            destination = ctx.resolve(change.get("move_to")) if change.get("move_to") else target
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(updated, encoding="utf-8")
            if destination != target:
                target.unlink()
            report.append(f"Updated {ctx.display_path(destination)}")
        return "\n".join(report)

    @tool("glob")
    def glob(pattern: str, path: str = ".", hidden: bool = False, limit: int = 100) -> str:
        """Find file paths by glob pattern, e.g. **/*.py. Limit defaults to 100."""
        ctx.permissions.require("glob", pattern)
        root = ctx.resolve(path)
        if not root.is_dir():
            return f"ENOENT: {ctx.display_path(root)}"
        results: list[str] = []
        try:
            for candidate in root.glob(pattern):
                name = candidate.name
                if not hidden and any(part.startswith(".") and part not in {".", ".."} for part in candidate.relative_to(root).parts):
                    continue
                results.append(ctx.display_path(candidate))
                if len(results) >= min(limit, 500):
                    break
        except (ValueError, OSError) as exc:
            return f"EGLOB: {exc}"
        return "\n".join(results) or "(no matches)"

    @tool("grep")
    def grep(
        pattern: str,
        path: str = ".",
        include: str | None = None,
        literal: bool = False,
        caseSensitive: bool = True,
        limit: int = 100,
    ) -> str:
        """Search file contents, returning path:line:preview. Regex by default."""
        ctx.permissions.require("grep", pattern)
        import re

        root = ctx.resolve(path)
        try:
            compiled = re.compile(pattern if not literal else re.escape(pattern),
                                  0 if caseSensitive else re.IGNORECASE)
        except re.error as exc:
            return f"EGREP: {exc}"
        matches: list[str] = []
        skip = {".git", "node_modules", "__pycache__", ".venv", "vendor"}
        files = [root] if root.is_file() else root.rglob("*")
        for candidate in files:
            if not candidate.is_file():
                continue
            parts = set(candidate.relative_to(root if root.is_dir() else root.parent).parts)
            if parts & skip:
                continue
            if include and not fnmatch.fnmatch(candidate.name, include):
                continue
            try:
                lines = candidate.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            for number, line in enumerate(lines, 1):
                if compiled.search(line):
                    matches.append(
                        f"{ctx.display_path(candidate)}:{number}: {truncate(line, 240)}"
                    )
                    if len(matches) >= min(limit, 500):
                        return truncate("\n".join(matches), ctx.settings.tool_output_chars)
        return truncate("\n".join(matches) or "(no matches)", ctx.settings.tool_output_chars)

    @tool("list_directory")
    def list_directory(path: str = ".") -> str:
        """List one directory with file/dir kinds (non-recursive)."""
        return read(path if path != "." else ".", 1, 100)

    return [read, write, edit, patch, glob, grep, list_directory]


def _parse_patch(text: str) -> list[dict[str, Any]] | str:
    changes: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    mode = ""
    for line in text.splitlines():
        if line.startswith("*** Begin Patch") or line.startswith("*** End Patch"):
            continue
        if line.startswith("*** Add File:"):
            current = {"kind": "add", "path": line.split(":", 1)[1].strip(), "lines": []}
            changes.append(current)
            mode = "add"
        elif line.startswith("*** Delete File:"):
            current = {"kind": "delete", "path": line.split(":", 1)[1].strip()}
            changes.append(current)
            mode = "delete"
        elif line.startswith("*** Update File:"):
            current = {"kind": "update", "path": line.split(":", 1)[1].strip(), "hunks": []}
            changes.append(current)
            mode = "update"
        elif line.startswith("*** Move to:"):
            if current is None:
                return "EPATCH: Move to without a file section"
            current["move_to"] = line.split(":", 1)[1].strip()
        elif line.startswith("@@"):
            if current and mode == "update":
                current["hunks"].append([])
        elif current and mode == "add" and line.startswith("+"):
            current["lines"].append(line[1:])
        elif current and mode == "update" and line[:1] in {" ", "-", "+"}:
            if not current["hunks"]:
                current["hunks"].append([])
            current["hunks"][-1].append(line)
        elif line.strip():
            return f"EPATCH: unrecognised line {line!r}"
    return changes


def _apply_hunks(original: str, hunks: list[list[str]]) -> str | None:
    lines = original.splitlines(keepends=True)
    for hunk in hunks:
        expected: list[str] = []
        replacement: list[str] = []
        for line in hunk:
            if line.startswith("-"):
                expected.append(line[1:])
            elif line.startswith("+"):
                replacement.append(line[1:])
            else:
                expected.append(line[1:] if line else "")
                replacement.append(line[1:] if line else "")
        if not expected:
            continue
        window = len(expected)
        found = -1
        for index in range(len(lines) - window + 1):
            if [item.rstrip("\r\n") for item in lines[index:index + window]] == expected:
                found = index
                break
        if found < 0:
            return None
        lines[found:found + window] = [item + "\n" for item in replacement]
    return "".join(lines)
