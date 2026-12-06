"""Linux/Niri grounding adapter for the core grounding port."""
from __future__ import annotations

import json
from typing import Any, Callable

from ..grounding import CompositeGrounding, GroundedElement, GroundedScene


class LinuxGrounding:
    def __init__(self, *, windows: Callable[[], list[dict]],
                 a11y: Callable[[], dict] | None = None,
                 ocr_boxes: Callable[[], list[dict]] | None = None,
                 vision: Any = None):
        self._windows = windows
        self._a11y = a11y
        self._ocr_boxes = ocr_boxes
        self._vision = vision

    def observe(self, target: str, *, budget_ms: int = 2000) -> GroundedScene:
        elements: list[GroundedElement] = []
        for window in self._windows() or []:
            if not isinstance(window, dict):
                continue
            title = str(window.get("title") or "")
            app_id = str(window.get("app_id") or window.get("appId") or "")
            window_id = window.get("id")
            if window_id is None:
                continue
            elements.append(GroundedElement(
                id=f"window:{window_id}", role="window",
                text=(title + " " + app_id).strip(),
                bounds=(0, 0, 0, 0), center=(0, 0),
                confidence=0.85, source="niri", actionable=True,
                state={"window_id": window_id, "app_id": app_id,
                       "title": title,
                       "focused": bool(window.get("is_focused")
                                       or window.get("focused"))}))
        if self._a11y is not None:
            try:
                result = self._a11y() or {}
            except Exception:
                result = {}
            for index, node in enumerate(result.get("nodes") or []):
                if not isinstance(node, dict) or not node.get("name"):
                    continue
                raw = node.get("bounds") if isinstance(node.get("bounds"), dict) else {}
                width = int(raw.get("width") or 0)
                height = int(raw.get("height") or 0)
                x = int(raw.get("x") or 0)
                y = int(raw.get("y") or 0)
                center = (x + width // 2, y + height // 2) if width and height else (0, 0)
                elements.append(GroundedElement(
                    id=f"a11y:{index}", role=str(node.get("role") or "control"),
                    text=str(node.get("name") or ""), bounds=(x, y, width, height),
                    center=center, confidence=0.7 if center != (0, 0) else 0.5,
                    source="a11y", actionable=center != (0, 0), state=dict(node)))
        if self._vision is not None:
            try:
                elements.extend(self._vision.observe(target).elements)
            except Exception:
                pass
        if self._ocr_boxes is not None:
            from .ocr_grounding import OcrGrounding
            try:
                ocr_scene = OcrGrounding(self._ocr_boxes).observe(target)
                elements.extend(ocr_scene.elements)
            except Exception:
                pass
        return GroundedScene(target, tuple(elements), timestamp=0.0)

    @staticmethod
    def locate(scene: GroundedScene, query: str) -> GroundedElement | None:
        return CompositeGrounding.locate(scene, query)
