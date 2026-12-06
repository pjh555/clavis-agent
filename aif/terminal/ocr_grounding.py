"""OCR control grounding adapter (boxes supplied by the OCR backend)."""
from __future__ import annotations

from typing import Callable, Iterable

from ..grounding import GroundedElement, GroundedScene


class OcrGrounding:
    def __init__(self, boxes: Callable[[], Iterable[dict]],
                 *, default_confidence: float = 0.55):
        self._boxes = boxes
        self._confidence = default_confidence

    def observe(self, target: str, *, budget_ms: int = 2000) -> GroundedScene:
        elements = []
        for index, item in enumerate(self._boxes() or []):
            if not isinstance(item, dict) or not str(item.get("text") or "").strip():
                continue
            bounds = item.get("bounds") or (0, 0, 0, 0)
            x, y, width, height = (int(value) for value in (
                list(bounds) + [0, 0, 0, 0])[:4])
            elements.append(GroundedElement(
                id=str(item.get("id") or f"ocr:{index}"),
                role="text", text=str(item.get("text") or ""),
                bounds=(x, y, width, height),
                center=(x + width // 2, y + height // 2),
                confidence=float(item.get("confidence") or self._confidence),
                source="ocr", actionable=bool(item.get("actionable", True)),
                state={"box": [x, y, width, height]}))
        return GroundedScene(target, tuple(elements))
