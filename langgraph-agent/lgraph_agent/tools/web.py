"""Web tools: webfetch and provider-backed websearch."""

from __future__ import annotations

import json
import os
import re
from html.parser import HTMLParser
from typing import Any

import httpx
from langchain_core.tools import StructuredTool, tool

from .context import ToolContext, truncate


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "svg", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self.skip += 1
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag in {"p", "div", "li", "h1", "h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)

    def text(self) -> str:
        text = "".join(self.parts)
        text = re.sub(r"[ \t]+", " ", text)
        return re.sub(r"\n\s*\n+", "\n", text).strip()


def build_web_tools(ctx: ToolContext) -> list[StructuredTool]:
    @tool("webfetch")
    async def webfetch(url: str, format: str = "markdown", timeout: int = 120) -> str:
        """Fetch an HTTP(S) URL as markdown, text, or html (max 120s)."""
        ctx.permissions.require("webfetch", url)
        if not url.startswith(("http://", "https://")):
            return "EWEBFETCH: only http:// and https:// URLs are supported"
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=min(timeout, 120)) as client:
                response = await client.get(url, headers={"User-Agent": "opencode-langgraph/2"})
                response.raise_for_status()
        except httpx.HTTPError as exc:
            return f"EWEBFETCH: {exc}"
        body = response.text
        if format == "html":
            return truncate(body, ctx.settings.tool_output_chars)
        if format == "text" or not response.headers.get("content-type", "").startswith("text/html"):
            return truncate(body, ctx.settings.tool_output_chars)
        parser = _TextExtractor()
        parser.feed(body)
        return truncate(parser.text(), ctx.settings.tool_output_chars)

    @tool("websearch")
    async def websearch(query: str) -> str:
        """Search the configured integration (Exa, Tavily, Brave, or DuckDuckGo) for current information."""
        ctx.permissions.require("websearch", query)
        exa = os.getenv("EXA_API_KEY", "").strip()
        tavily = os.getenv("TAVILY_API_KEY", "").strip()
        brave = os.getenv("BRAVE_API_KEY", "").strip()
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                if exa:
                    response = await client.post(
                        "https://api.exa.ai/search",
                        headers={"x-api-key": exa},
                        json={"query": query, "numResults": 8},
                    )
                    response.raise_for_status()
                    items = response.json().get("results", [])
                    return _format(items, lambda item: (
                        item.get("title", ""), item.get("url", ""), str(item.get("text", ""))[:500]
                    ))
                if tavily:
                    response = await client.post(
                        "https://api.tavily.com/search",
                        json={"api_key": tavily, "query": query, "max_results": 8},
                    )
                    response.raise_for_status()
                    items = response.json().get("results", [])
                    return _format(items, lambda item: (
                        item.get("title", ""), item.get("url", ""), str(item.get("content", ""))[:500]
                    ))
                if brave:
                    response = await client.get(
                        "https://api.search.brave.com/res/v1/web/search",
                        headers={"X-Subscription-Token": brave},
                        params={"q": query, "count": 8},
                    )
                    response.raise_for_status()
                    items = response.json().get("web", {}).get("results", [])
                    return _format(items, lambda item: (
                        item.get("title", ""), item.get("url", ""), str(item.get("description", ""))[:500]
                    ))
                response = await client.get(
                    "https://html.duckduckgo.com/html/",
                    params={"q": query},
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                response.raise_for_status()
                parser = _TextExtractor()
                parser.feed(response.text)
                return truncate(parser.text(), ctx.settings.tool_output_chars)
        except httpx.HTTPError as exc:
            return f"EWEBSEARCH: {exc}"

    return [webfetch, websearch]


def _format(items: list[dict[str, Any]], extract: Any) -> str:
    lines: list[str] = []
    for item in items:
        title, url, snippet = extract(item)
        lines.append(f"{title}\n{url}\n{snippet}\n")
    return "\n".join(lines) or "(no results)"
