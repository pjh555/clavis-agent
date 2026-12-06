"""Grounding port and multi-source fusion for desktop/Android control detection.

This is the v2 implementation.  Sources (Niri, a11y, UIA, OCR, vision) produce
elements with a stable structural key.  Fusion uses a pairwise assignment
(Hungarian algorithm) over an IoU/text/role match score, followed by Bayesian
confidence combination.  It is deterministic and does not require a model.

The older public API (``CompositeGrounding.locate``, ``GroundedElement``,
``GroundedScene``, ``FixtureGrounding``) remains compatible.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol


_SOURCE_PRIORITY = {"uia": 5, "a11y": 4, "niri": 3, "vision": 2, "ocr": 1,
                    "fixture": 0, "unknown": 0}
_SOURCE_PRIOR = {"uia": 0.92, "a11y": 0.88, "niri": 0.82, "vision": 0.68,
                 "ocr": 0.55, "fixture": 0.85, "unknown": 0.4}


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _stable_key(role: str, text: str, bounds: tuple[int, int, int, int],
                depth: int = 0) -> str:
    normalized = _norm_text(text)[:80]
    # 8px buckets tolerate small detection jitter while keeping distinct
    # controls apart.
    bucket = tuple(int(value // 8) for value in bounds)
    raw = f"{role}|{normalized}|{bucket}|{int(depth)}"
    return "el_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class GroundedElement:
    id: str
    role: str
    text: str
    bounds: tuple[int, int, int, int]
    center: tuple[int, int]
    confidence: float = 0.5
    source: str = "unknown"
    actionable: bool = True
    state: dict[str, Any] = field(default_factory=dict)
    stable_key: str = ""
    source_confidence: float = 0.0
    depth: int = 0

    def __post_init__(self) -> None:
        if not self.stable_key:
            object.__setattr__(self, "stable_key",
                               _stable_key(self.role, self.text, self.bounds,
                                           self.depth))
        if not self.source_confidence:
            object.__setattr__(self, "source_confidence", float(self.confidence))
        if not self.center:
            x, y, w, h = self.bounds
            object.__setattr__(self, "center", (x + w // 2, y + h // 2))

    def as_dict(self) -> dict:
        return {"id": self.id, "role": self.role, "text": self.text,
                "bounds": list(self.bounds), "center": list(self.center),
                "confidence": round(self.confidence, 3), "source": self.source,
                "actionable": self.actionable, "state": dict(self.state),
                "stable_key": self.stable_key,
                "source_confidence": round(self.source_confidence, 3),
                "depth": self.depth}


@dataclass(frozen=True)
class GroundedScene:
    target: str
    elements: tuple[GroundedElement, ...]
    screenshot: str = ""
    timestamp: float = 0.0
    fingerprint: str = ""
    sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.fingerprint:
            keys = "\n".join(sorted(item.stable_key for item in self.elements))
            object.__setattr__(
                self, "fingerprint",
                "scene_" + hashlib.sha1(keys.encode("utf-8")).hexdigest()[:16])
        if not self.sources:
            object.__setattr__(
                self, "sources",
                tuple(sorted({item.source for item in self.elements})))

    def as_dict(self) -> dict:
        return {"target": self.target,
                "elements": [item.as_dict() for item in self.elements],
                "screenshot": self.screenshot, "timestamp": self.timestamp,
                "fingerprint": self.fingerprint,
                "sources": list(self.sources)}


class GroundingProvider(Protocol):
    def observe(self, target: str, *, budget_ms: int = 2000) -> GroundedScene: ...

    def locate(self, scene: GroundedScene, query: str) -> GroundedElement | None: ...


@dataclass(frozen=True)
class GroundingPolicy:
    min_confidence: float = 0.5
    require_actionable: bool = True
    min_match: float = 0.55

    def accepts(self, element: GroundedElement) -> bool:
        return (element.confidence >= self.min_confidence
                and (not self.require_actionable or element.actionable))


class CompositeGrounding:
    def __init__(self, sources: Iterable[tuple[str, Any]] = ()):
        self.sources = list(sources)

    def observe(self, target: str, *, budget_ms: int = 2000) -> GroundedScene:
        elements: list[GroundedElement] = []
        screenshot = ""
        source_names = []
        for name, source in self.sources:
            try:
                scene = source.observe(target, budget_ms=budget_ms)
            except Exception:
                continue
            if not isinstance(scene, GroundedScene):
                continue
            source_names.append(str(name or (scene.sources[0] if scene.sources else "unknown")))
            elements.extend(scene.elements)
            screenshot = screenshot or scene.screenshot
        fused = fuse_elements(elements)
        return GroundedScene(target, tuple(fused), screenshot=screenshot,
                             timestamp=time.time(),
                             sources=tuple(sorted(set(source_names))))

    @staticmethod
    def locate(scene: GroundedScene, query: str,
               policy: GroundingPolicy | None = None) -> GroundedElement | None:
        needle = _norm_text(query)
        if not needle:
            return None
        rule = policy or GroundingPolicy()
        candidates = [item for item in scene.elements if rule.accepts(item)]
        if not candidates:
            return None
        exact = [item for item in candidates
                 if needle in (_norm_text(item.text), _norm_text(item.role),
                               _norm_text(item.id), _norm_text(item.stable_key))]
        if exact:
            return max(exact, key=_rank)
        scored = [(match_score(needle, item), item) for item in candidates]
        scored = [(score, item) for score, item in scored
                  if score >= rule.min_match]
        if not scored:
            return None
        return max(scored, key=lambda pair: (pair[0], _rank(pair[1])))[1]


def fuse_elements(elements: list[GroundedElement], *,
                  threshold: float = 0.58) -> list[GroundedElement]:
    """Fuse multiple sources pairwise with Hungarian assignment.

    Each source group is merged into an accumulated list.  Hungarian assignment
    finds the globally best one-to-one pairing under a match score; only pairs
    above ``threshold`` are merged, so unrelated controls remain separate.
    """
    if not elements:
        return []
    groups: dict[str, list[GroundedElement]] = {}
    for item in elements:
        groups.setdefault(item.source or "unknown", []).append(item)
    ordered_sources = sorted(
        groups, key=lambda name: (_SOURCE_PRIORITY.get(name, 0), _SOURCE_PRIOR[name]),
        reverse=True)
    fused = list(groups[ordered_sources[0]])
    for source in ordered_sources[1:]:
        fused = _fuse_pair(fused, groups[source], threshold=threshold)
    return fused


def match_score(query: str, element: GroundedElement) -> float:
    """Text/role match used by fuzzy locate."""
    q = _norm_text(query)
    if q == _norm_text(element.stable_key):
        return 1.0
    return text_match_score(q, element.text, element.role)


def text_match_score(query: str, text: str, role: str = "") -> float:
    """Fuzzy text/role score shared by locate and platform verifiers."""
    q = _norm_text(query)
    target = _norm_text(text)
    if not q:
        return 0.0
    if q == target or q == _norm_text(role):
        return 1.0
    if q in target or target in q:
        return 0.92
    text_score = _text_similarity(q, target)
    role_score = _text_similarity(q, _norm_text(role)) * 0.75
    return min(1.0, max(text_score, role_score))


def _fuse_pair(left: list[GroundedElement], right: list[GroundedElement], *,
               threshold: float) -> list[GroundedElement]:
    if not left:
        return list(right)
    if not right:
        return list(left)
    if len(left) <= len(right):
        assign = _assign([[1.0 - _pair_score(a, b) for b in right]
                          for a in left])
        pairs = [(left[i], right[j]) for i, j in enumerate(assign) if j >= 0]
        used_right = {j for j in assign if j >= 0}
        unmatched_left = [left[i] for i, j in enumerate(assign) if j < 0]
        unmatched_right = [b for j, b in enumerate(right) if j not in used_right]
    else:
        assign = _assign([[1.0 - _pair_score(b, a) for a in left]
                          for b in right])
        pairs = [(left[j], right[i]) for i, j in enumerate(assign) if j >= 0]
        used_left = {j for j in assign if j >= 0}
        unmatched_left = [a for i, a in enumerate(left) if i not in used_left]
        unmatched_right = [right[i] for i, j in enumerate(assign) if j < 0]
    out: list[GroundedElement] = []
    for a, b in pairs:
        score = _pair_score(a, b)
        if score >= threshold:
            out.append(_merge_two(a, b))
        else:
            out.extend([a, b])
    return out + unmatched_left + unmatched_right


def _merge_two(a: GroundedElement, b: GroundedElement) -> GroundedElement:
    base, other = ((a, b) if _rank(a) >= _rank(b) else (b, a))
    total = max(1e-6, base.confidence + other.confidence)
    bounds = tuple(
        int(round((base.bounds[i] * base.confidence
                   + other.bounds[i] * other.confidence) / total))
        for i in range(4)
    )
    center = (bounds[0] + bounds[2] // 2, bounds[1] + bounds[3] // 2)
    p1 = min(0.99, base.confidence * _SOURCE_PRIOR.get(base.source, 0.4))
    p2 = min(0.99, other.confidence * _SOURCE_PRIOR.get(other.source, 0.4))
    confidence = 1.0 - (1.0 - p1) * (1.0 - p2)
    if _text_similarity(_norm_text(base.text), _norm_text(other.text)) > 0.8:
        confidence = min(0.99, confidence + 0.04)
    state = dict(base.state)
    state.update(dict(other.state))
    return GroundedElement(
        id=base.id, role=base.role,
        text=base.text if len(base.text) >= len(other.text) else other.text,
        bounds=bounds, center=center, confidence=round(confidence, 3),
        source=base.source, actionable=base.actionable or other.actionable,
        state=state, stable_key=base.stable_key,
        source_confidence=round(max(base.source_confidence,
                                    other.source_confidence), 3),
        depth=base.depth,
    )


def _pair_score(a: GroundedElement, b: GroundedElement) -> float:
    iou = _iou(a.bounds, b.bounds)
    text = _text_similarity(_norm_text(a.text), _norm_text(b.text))
    role = 1.0 if _norm_text(a.role) == _norm_text(b.role) and a.role else 0.0
    center = _center_similarity(a.center, b.center, a.bounds, b.bounds)
    return 0.55 * iou + 0.28 * text + 0.10 * role + 0.07 * center


def _center_similarity(a: tuple[int, int], b: tuple[int, int],
                       abox: tuple[int, int, int, int],
                       bbox: tuple[int, int, int, int]) -> float:
    scale = max(1.0, math.sqrt(max(1, abox[2] * abox[3]))
                + math.sqrt(max(1, bbox[2] * bbox[3])))
    distance = math.dist(a, b)
    return max(0.0, 1.0 - distance / scale)


def _text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.92
    return max(difflib.SequenceMatcher(None, a, b).ratio(),
               _token_overlap(a, b))


def _token_overlap(a: str, b: str) -> float:
    left = set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", a))
    right = set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", b))
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _rank(element: GroundedElement) -> tuple[float, float]:
    return (element.confidence, _SOURCE_PRIORITY.get(element.source, 0))


def _assign(cost: list[list[float]]) -> list[int]:
    """Hungarian assignment for rectangular cost matrices.

    Returns one column index (or -1) for each row, minimizing total cost.
    """
    n = len(cost)
    if n == 0:
        return []
    m = len(cost[0]) if cost else 0
    if m == 0:
        return [-1] * n
    transposed = n > m
    if transposed:
        cost = [[cost[i][j] for i in range(n)] for j in range(m)]
        n, m = m, n
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = float("inf")
            j1 = 0
            for j in range(1, m + 1):
                if used[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    result = [-1] * n
    for j in range(1, m + 1):
        if p[j] and p[j] <= n:
            result[p[j] - 1] = j - 1
    if transposed:
        original = [-1] * m
        for row, col in enumerate(result):
            if col >= 0:
                original[col] = row
        return original
    return result


class FixtureGrounding:
    """Deterministic provider backed by a JSON fixture (CI and eval tier)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._data = json.loads(self.path.read_text(encoding="utf-8"))

    def observe(self, target: str, *, budget_ms: int = 2000) -> GroundedScene:
        value = self._data.get(target, self._data)
        elements = []
        for index, item in enumerate(value.get("elements") or []):
            elements.append(GroundedElement(
                id=str(item.get("id") or f"e{index + 1}"),
                role=str(item.get("role") or ""),
                text=str(item.get("text") or ""),
                bounds=tuple(int(v) for v in (item.get("bounds") or (0, 0, 0, 0))),
                center=tuple(int(v) for v in (item.get("center") or (0, 0))),
                confidence=float(item.get("confidence") or 0.8),
                source=str(item.get("source") or "fixture"),
                actionable=bool(item.get("actionable", True)),
                state=dict(item.get("state") or {}),
                stable_key=str(item.get("stable_key") or ""),
                depth=int(item.get("depth") or 0)))
        return GroundedScene(target, tuple(elements),
                             screenshot=str(value.get("screenshot") or ""),
                             timestamp=time.time())


def _merge(elements: list[GroundedElement], threshold: float = 0.65) -> list[GroundedElement]:
    """Backward-compatible alias for the v2 fusion."""
    return fuse_elements(elements, threshold=min(0.58, threshold))


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    left, top = max(ax, bx), max(ay, by)
    right, bottom = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    intersection = max(0, right - left) * max(0, bottom - top)
    union = aw * ah + bw * bh - intersection
    return intersection / union if union > 0 else 0.0
