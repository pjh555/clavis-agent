"""Executable desktop guide helpers: locate OCR blocks, parse simple actions."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

_KEY = re.compile(r"\b(ctrl|control|alt|shift|super|meta)\s*\+\s*([a-z0-9])\b", re.I)
_TYPE = re.compile(r"(?:输入|填写|键入|type)\s*[「\"']?(.{1,200}?)[」\"']?\s*$", re.I)


@dataclass(frozen=True)
class LocatedBlock:
    text: str
    x: int
    y: int
    score: float
    bounds: tuple[int, int, int, int]

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "x": self.x, "y": self.y,
                "score": round(self.score, 3), "bounds": list(self.bounds)}


def locate_block(blocks: Iterable[Mapping[str, Any]], target: str, *,
                 prepared_size: Iterable[int] = (0, 0),
                 capture_size: Iterable[int] = (0, 0),
                 geometry: Mapping[str, Any] | None = None) -> LocatedBlock | None:
    wanted = str(target or "").strip().casefold()
    if not wanted:
        return None
    prep_w, prep_h = (list(prepared_size) + [0, 0])[:2]
    cap_w, cap_h = (list(capture_size) + [0, 0])[:2]
    geo = geometry if isinstance(geometry, Mapping) else {}
    offset_x = int(geo.get("x") or 0)
    offset_y = int(geo.get("y") or 0)
    sx = (float(cap_w) / float(prep_w)) if prep_w and cap_w else 1.0
    sy = (float(cap_h) / float(prep_h)) if prep_h and cap_h else 1.0
    best = None
    for block in blocks or ():
        if not isinstance(block, Mapping):
            continue
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        haystack = text.casefold()
        score = 1.0 if haystack == wanted else (
            0.8 if wanted in haystack else (
                0.55 if haystack in wanted else 0.0))
        if score <= 0:
            continue
        x1 = int(block.get("x1") or 0)
        y1 = int(block.get("y1") or 0)
        x2 = int(block.get("x2") or 0)
        y2 = int(block.get("y2") or 0)
        if x2 <= x1 or y2 <= y1:
            continue
        sx1, sy1 = int(x1 * sx) + offset_x, int(y1 * sy) + offset_y
        sx2, sy2 = int(x2 * sx) + offset_x, int(y2 * sy) + offset_y
        candidate = LocatedBlock(text, (sx1 + sx2) // 2, (sy1 + sy2) // 2,
                                 score, (sx1, sy1, sx2, sy2))
        if best is None or candidate.score > best.score:
            best = candidate
    return best


def locate_a11y(nodes: Iterable[Mapping[str, Any]], target: str) -> LocatedBlock | None:
    wanted = str(target or "").strip().casefold()
    if not wanted:
        return None
    best = None
    for node in nodes or ():
        if not isinstance(node, Mapping):
            continue
        name = str(node.get("name") or node.get("description") or "").strip()
        if not name:
            continue
        haystack = name.casefold()
        score = 1.0 if haystack == wanted else (
            0.8 if wanted in haystack else (
                0.55 if haystack in wanted else 0.0))
        if score <= 0:
            continue
        bounds = node.get("bounds")
        if not isinstance(bounds, Mapping):
            continue
        x = int(bounds.get("x") or 0)
        y = int(bounds.get("y") or 0)
        width = int(bounds.get("width") or 0)
        height = int(bounds.get("height") or 0)
        if width <= 0 or height <= 0:
            continue
        candidate = LocatedBlock(name, x + width // 2, y + height // 2,
                                 score, (x, y, x + width, y + height))
        if best is None or candidate.score > best.score:
            best = candidate
    return best


def key_shortcut(instruction: str) -> tuple[str, tuple[str, ...]] | None:
    match = _KEY.search(str(instruction or ""))
    if not match:
        return None
    modifier = match.group(1).casefold()
    modifier = "ctrl" if modifier == "control" else modifier
    return match.group(2).casefold(), (modifier,)


def type_text(instruction: str) -> str:
    match = _TYPE.search(str(instruction or "").strip())
    return match.group(1).strip() if match else ""
