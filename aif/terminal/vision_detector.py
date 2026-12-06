"""Vision-model control detector used by VisionGrounding."""
from __future__ import annotations

import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Any, Callable

from ..cognitive.base import ModelRequest


_PROMPT = (
    "Detect actionable GUI controls in this screenshot. Return ONLY a JSON array. "
    "Each item: {\"text\": string, \"role\": string, \"bounds\": [x,y,width,height], "
    "\"confidence\": 0..1}. Use bounds [x1,y1,x2,y2] normalized to 0..1000. Include buttons, fields, tabs, "
    "menu items and clickable icons; skip decorative text."
)


class VisionControlDetector:
    def __init__(self, *, provider_getter: Callable[[], Any],
                 capture: Callable[[], dict], max_bytes: int = 20 * 1024 * 1024,
                 prepare: Callable[[str], tuple] | None = None,
                 screen_size: Callable[[], tuple[int, int]] | None = None):
        self._provider = provider_getter
        self._capture = capture
        self._max_bytes = max_bytes
        self._prepare = prepare
        self._screen_size = screen_size

    def detect(self, target: str = "desktop") -> list[dict]:
        shot = self._capture() or {}
        path = Path(str(shot.get("path") or "")).expanduser()
        if not path.is_file() or path.stat().st_size > self._max_bytes:
            return []
        scale_x = scale_y = 1.0
        prepared_w = prepared_h = 0
        if self._prepare is not None:
            try:
                prepared = self._prepare(str(path))
                path = Path(prepared[0])
                scale_x, scale_y = float(prepared[1]), float(prepared[2])
                if len(prepared) >= 5:
                    prepared_w, prepared_h = int(prepared[3]), int(prepared[4])
            except Exception:
                scale_x = scale_y = 1.0
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        try:
            provider = self._provider()
            caps = provider.capabilities()
        except Exception:
            return []
        if not getattr(caps, "vision", False):
            return []
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        try:
            reply = provider.complete(ModelRequest(
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _PROMPT},
                        {"type": "image_url",
                         "image_url": {"url": f"data:{mime};base64,{encoded}"}},
                    ],
                }],
                max_tokens=2000, temperature=0.1,
                options={"surface": "control-detection"}))
        except Exception:
            return []
        boxes = _parse(str(getattr(reply, "text", "") or ""))
        if prepared_w and prepared_h and boxes:
            max_coord = max(max(item["bounds"][0], item["bounds"][1],
                                item["bounds"][0] + item["bounds"][2],
                                item["bounds"][1] + item["bounds"][3])
                            for item in boxes)
            # Qwen VL commonly returns 0..1000 normalized boxes even when
            # asked for pixels. Detect that shape by comparing with the image.
            normalized = max_coord > max(prepared_w, prepared_h)
            original_w, original_h = (self._screen_size()
                                      if self._screen_size is not None
                                      else (prepared_w * scale_x,
                                            prepared_h * scale_y))
            mapped = []
            for item in boxes:
                x, y, width, height = item["bounds"]
                if normalized:
                    x = int(x / 1000 * original_w)
                    y = int(y / 1000 * original_h)
                    width = max(1, int(width / 1000 * original_w))
                    height = max(1, int(height / 1000 * original_h))
                else:
                    sx = original_w / max(1, prepared_w)
                    sy = original_h / max(1, prepared_h)
                    x, y = int(x * sx), int(y * sy)
                    width, height = max(1, int(width * sx)), max(1, int(height * sy))
                mapped.append({**item, "bounds": (x, y, width, height)})
            boxes = mapped
        return boxes


def _parse(text: str) -> list[dict]:
    """Parse complete or truncated JSON objects from a model response."""
    out = []
    for match in re.finditer(r"\{[^{}]*\}", str(text or "")):
        try:
            item = json.loads(match.group(0))
        except (TypeError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        bounds = item.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            continue
        try:
            x1, y1, x2, y2 = (int(number) for number in bounds)
        except (TypeError, ValueError):
            continue
        if x2 <= x1 or y2 <= y1:
            continue
        out.append({"text": str(item.get("text") or ""),
                    "role": str(item.get("role") or "control"),
                    "bounds": (x1, y1, x2 - x1, y2 - y1),
                    "confidence": float(item.get("confidence") or 0.6)})
    return out
