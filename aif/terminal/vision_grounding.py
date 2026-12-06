"""Vision control-detection adapter; the detector itself is injected."""
from __future__ import annotations

from typing import Callable, Iterable

from ..grounding import GroundedElement, GroundedScene


class VisionGrounding:
    def __init__(self, detect: Callable[[str], Iterable[dict]],
                 *, default_confidence: float = 0.6):
        self._detect = detect
        self._confidence = default_confidence

    def observe(self, target: str, *, budget_ms: int = 2000) -> GroundedScene:
        elements = []
        for index, item in enumerate(self._detect(target) or []):
            if not isinstance(item, dict):
                continue
            bounds = item.get("bounds") or (0, 0, 0, 0)
            x, y, width, height = (int(value) for value in (
                list(bounds) + [0, 0, 0, 0])[:4])
            elements.append(GroundedElement(
                id=str(item.get("id") or f"vision:{index}"),
                role=str(item.get("role") or "control"),
                text=str(item.get("text") or ""),
                bounds=(x, y, width, height),
                center=(x + width // 2, y + height // 2),
                confidence=float(item.get("confidence") or self._confidence),
                source="vision", actionable=bool(item.get("actionable", True)),
                state=dict(item.get("state") or {})))
        return GroundedScene(target, tuple(elements))
