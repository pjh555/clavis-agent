"""L4 - Context graph & memory.

This is a view over the unified :class:`aif.memory_hub.MemoryHub`.  It extracts
durable entities from a turn (paths, URLs, app names, explicit preferences) and
provides a compact context block for the planner/model.  Conversation memory is
not a separate store; it is the ``context`` namespace in the same memory table
used by plans and episodes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .events import EventStore
from .memory_hub import MemoryHub
from .perception import extract_references


PREFERENCE_RE = re.compile(r"(我(?:更)?喜欢|我习惯|以后都|always|I prefer)\s*([^。；;\n]{1,80})", re.I)
FACT_RE = re.compile(r"(?:记住|remember(?:\s+that)?)\s*[：: ]*([^。\n]{1,160})", re.I)


@dataclass
class MemoryHit:
    key: str
    value: str
    kind: str = "fact"
    score: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)


class ContextGraph:
    def __init__(self, store: EventStore, *, embedder: Any | None = None):
        self.store = store
        self.hub = MemoryHub(store.path, embedder=embedder)

    def remember_turn(self, session_id: str, user_text: str, assistant_text: str = "",
                      *, environment: dict | None = None) -> list[str]:
        ids: list[str] = []
        # Durable facts/preferences/entities are user-scoped, not conversation
        # scoped.  Session-scoped storage made "长期记忆" disappear as soon as
        # the user opened a new chat.
        for match in FACT_RE.finditer(user_text or ""):
            fact = match.group(1).strip()
            if fact:
                ids.append(str(self.hub.put(
                    "context", "fact", fact, fact, session_id="",
                    source="user", confidence=0.9)))
        for match in PREFERENCE_RE.finditer(user_text or ""):
            preference = match.group(2).strip()
            if preference:
                ids.append(str(self.hub.put(
                    "context", "preference", preference, preference,
                    session_id="", source="user", confidence=0.9)))
        for ref in extract_references(user_text or ""):
            if ref.kind in ("file", "url"):
                ids.append(str(self.hub.put(
                    "context", "entity", ref.uri, ref.uri,
                    session_id="", source="perception",
                    meta={"label": ref.label}, confidence=0.8)))
        env = environment or {}
        for app in (env.get("installed_apps") or [])[:8]:
            name = str(app.get("name") or "")
            if name and name in (user_text or ""):
                ids.append(str(self.hub.put(
                    "context", "entity", name, name, session_id="",
                    source="environment", meta={"id": app.get("id", "")},
                    confidence=0.75)))
        if assistant_text:
            summary = re.sub(r"\s+", " ", assistant_text).strip()[:240]
            if summary:
                ids.append(str(self.hub.put(
                    "context", "episode", "last_answer", summary,
                    session_id=session_id, source="assistant",
                    confidence=0.7)))
        return [item for item in ids if item and item != "0"]

    def recall(self, query: str, *, session_id: str = "", limit: int = 8) -> list[MemoryHit]:
        rows = []
        if session_id:
            rows.extend(self.hub.search(
                query, namespaces=("context",), session_id=session_id,
                exact_session=True, limit=limit))
        rows.extend(self.hub.search(
            query, namespaces=("context",), session_id="",
            exact_session=True, limit=limit))
        merged: dict[tuple[str, str, str], MemoryHit] = {}
        for row in rows:
            hit = MemoryHit(key=row.key, value=row.value, kind=row.kind,
                            score=row.score, meta=row.meta)
            key = (hit.kind, hit.key, hit.value)
            current = merged.get(key)
            if current is None or hit.score > current.score:
                merged[key] = hit
        hits = sorted(merged.values(), key=lambda item: item.score, reverse=True)
        return hits[:max(1, int(limit))]

    def context_block(self, query: str, *, session_id: str = "", limit: int = 6) -> str:
        hits = self.recall(query, session_id=session_id, limit=limit)
        if not hits:
            return ""
        lines = ["来自长期记忆（仅在相关时使用）："]
        for hit in hits:
            label = {"preference": "偏好", "entity": "实体",
                     "episode": "上一轮"}.get(hit.kind, "事实")
            lines.append(f"- [{label}] {hit.value}")
        return "\n".join(lines)

    def summarize_session(self, session_id: str, messages: Iterable[dict],
                          limit: int = 400) -> str:
        parts = []
        for message in messages:
            content = str(message.get("content") or "")
            role = str(message.get("role") or "")
            if content:
                parts.append(f"{role}: {content}")
        summary = re.sub(r"\s+", " ", " | ".join(parts))[:limit]
        if summary:
            self.store.upsert_session(session_id, summary=summary)
        return summary
