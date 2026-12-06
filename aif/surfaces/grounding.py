"""Grounding collector for live, informed companion speech.

A companion line should not come from a fixed script, nor from a model with no
context.  This module gathers three kinds of material for the current moment:

* local knowledge (the user's own stored preferences/facts),
* live web results (what is current *now*: patches, news, song info, guides),
* an optional short read of the top result for concrete detail.

Providers are injected, so the logic is deterministic in tests and the terminal
adapter owns all network/db access.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Grounding:
    query: str
    local: list[dict] = field(default_factory=list)
    web: list[dict] = field(default_factory=list)
    detail: str = ""
    summary: str = ""

    def as_dict(self) -> dict:
        return {"query": self.query, "local": self.local, "web": self.web,
                "detail": self.detail[:600], "summary": self.summary}

    def prompt_text(self, limit: int = 1200) -> str:
        parts: list[str] = []
        if self.local:
            parts.append("本地资料：" + "；".join(
                f"{item.get('domain', '')}:{item.get('value', '')}"
                for item in self.local[:4]))
        if self.web:
            parts.append("实时网络：" + "；".join(
                f"{item.get('title', '')}（{item.get('url', '')}）"
                for item in self.web[:3]))
        if self.detail:
            parts.append("页面摘要：" + self.detail[:300])
        return "\n".join(parts)[:limit]


def build_grounding(query: str, *, local_search: Callable[[str], list[dict]] | None = None,
                    web_search: Callable[[str], list[dict]] | None = None,
                    read_top: Callable[[str], str] | None = None,
                    max_local: int = 4, max_web: int = 3) -> Grounding:
    query = str(query or "").strip()
    result = Grounding(query=query)
    if not query:
        return result
    if local_search:
        try:
            result.local = [dict(item) for item in (local_search(query) or [])[:max_local]
                            if isinstance(item, dict)]
        except Exception:
            pass
    if web_search:
        try:
            result.web = [dict(item) for item in (web_search(query) or [])[:max_web]
                          if isinstance(item, dict)]
        except Exception:
            pass
    if read_top and result.web:
        url = str(result.web[0].get("url") or "")
        if url.startswith(("http://", "https://")):
            try:
                result.detail = str(read_top(url) or "")[:600]
            except Exception:
                pass
    result.summary = result.prompt_text()
    return result
