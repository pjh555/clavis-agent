"""Structured intent grammar for the 'do it' path.

Inspired by UI-TARS's structured action parser: natural language is reduced to
a small, explicit verb + slots schema before any tool is called.  This makes
the agent's actions inspectable and testable instead of hiding them in a chain
of regular expressions.

The verbs are *semantic* (open/play/search/howto/...) rather than GUI
primitives; GUI grounding stays inside ``app_task`` / the capability layer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

VERBS = (
    "howto", "open", "play", "search", "screenshot", "annotate", "operate", "chat",
)

# Ordered: the most specific intent wins.
_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("howto", re.compile(
        r"怎么玩|怎么打|怎么过|怎么弄|怎么搭配|玩法|攻略|教学|教程|新手|入门|"
        r"how\s*(?:to|do)|guide\s*me", re.I)),
    ("screenshot", re.compile(r"截.{0,2}图|截屏|抓图|screen\s*shot", re.I)),
    ("annotate", re.compile(r"划重点|圈重点|圈出|总结(?:当前|这个|这份)?(?:页面|文档|屏幕)?", re.I)),
    ("play", re.compile(r"播放|放一首|来一首|听(?:一)?(?:首|下|歌)|看.{0,8}(?:视频|电影|番剧)", re.I)),
    ("search", re.compile(r"搜索|搜一下|查一下|找一下|搜搜|search\s+for", re.I)),
    ("open", re.compile(r"打开|启动|开一下|进入|launch|open\s+(?:app|the)", re.I)),
    ("operate", re.compile(r"让\s*ai\s*操作|帮我操作|设置|点击|关掉|切换", re.I)),
)

_PREFIX = re.compile(
    r"^(?:请|帮我|给我|麻烦)?\s*"
    r"(?:怎么玩|怎么打|怎么过|怎么弄|怎么搭配|玩法|攻略|教学|教程|新手|入门|"
    r"截图|截屏|播放|放一首|来一首|听一首|听一下|搜索|搜一下|查一下|找一下|"
    r"打开|启动|开一下|进入|划重点|圈重点|圈出|总结|设置|点击|关掉|切换)\s*",
    re.I,
)


@dataclass
class ActionIntent:
    verb: str
    raw: str
    app_ref: str = ""
    slots: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0

    def as_dict(self) -> dict:
        return {"verb": self.verb, "raw": self.raw, "app_ref": self.app_ref,
                "slots": dict(self.slots), "confidence": round(self.confidence, 3)}


def parse_intent(text: str, *, app_name: str = "", app_category: str = "",
                 installed_names: tuple[str, ...] = ()) -> ActionIntent | None:
    """Reduce an utterance to a verb + slots.  No tool is called here."""
    raw = str(text or "").strip()
    if not raw:
        return None
    verb = ""
    for candidate, pattern in _PATTERNS:
        if pattern.search(raw):
            verb = candidate
            break
    if not verb:
        return None
    if verb == "annotate" and app_category not in ("docs", "coding", "other", ""):
        # Summarizing a game/music window is never the right action.
        return None

    query = _PREFIX.sub("", raw).strip(" ，。？?！!") or raw
    app_ref = app_name
    if not app_ref:
        for name in installed_names:
            if name and name.casefold() in raw.casefold():
                app_ref = name
                break
    slots: dict[str, Any] = {"goal": raw, "query": query}
    if verb == "howto":
        slots["topic"] = app_ref or query
    if verb == "annotate":
        slots["goal"] = raw
    confidence = 0.9
    if not app_ref and verb in ("howto", "open", "play", "annotate"):
        confidence -= 0.15
    if verb == "chat":
        confidence = 0.4
    return ActionIntent(verb=verb, raw=raw, app_ref=app_ref,
                        slots=slots, confidence=max(0.2, confidence))
