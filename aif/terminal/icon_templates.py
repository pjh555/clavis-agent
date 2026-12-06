"""Small, local icon-template memory for generic GUI controls.

The first successful tap on an icon can be cropped and stored.  Later scans use
normalized template matching over a few scales, so controls such as back,
menu, check or app-specific toolbar buttons do not need a full-screen OCR call.
"""
from __future__ import annotations

import re
import time
import uuid
from pathlib import Path

import cv2
import numpy as np


def _safe(label: str) -> str:
    value = re.sub(r"[^a-z0-9_\-\u4e00-\u9fff]+", "_", str(label or "").casefold())
    return value.strip("_")[:40] or "icon"


class IconTemplateStore:
    def __init__(self, path: str | Path, *, max_per_label: int = 8):
        self.path = Path(path).expanduser()
        self.path.mkdir(parents=True, exist_ok=True)
        self.max_per_label = max(1, int(max_per_label))
        self._ensure_builtins()

    def _ensure_builtins(self) -> None:
        existing = {item.name.split("~", 1)[0]
                    for item in self.path.glob("*~*.png")}
        for label, painter in (
            ("close", self._paint_close),
            ("back", self._paint_back),
            ("menu", self._paint_menu),
            ("more", self._paint_more),
            ("check", self._paint_check),
            ("plus", self._paint_plus),
            ("search", self._paint_search),
            ("settings", self._paint_settings),
        ):
            if label in existing:
                continue
            image = np.zeros((64, 64), dtype=np.uint8)
            painter(image)
            cv2.imwrite(str(self.path / f"{label}~builtin.png"), image)

    @staticmethod
    def _paint_close(image: np.ndarray) -> None:
        cv2.line(image, (18, 18), (46, 46), 255, 6, cv2.LINE_AA)
        cv2.line(image, (46, 18), (18, 46), 255, 6, cv2.LINE_AA)

    @staticmethod
    def _paint_back(image: np.ndarray) -> None:
        cv2.line(image, (46, 32), (18, 32), 255, 6, cv2.LINE_AA)
        cv2.line(image, (18, 32), (32, 18), 255, 6, cv2.LINE_AA)
        cv2.line(image, (18, 32), (32, 46), 255, 6, cv2.LINE_AA)

    @staticmethod
    def _paint_menu(image: np.ndarray) -> None:
        for y in (20, 32, 44):
            cv2.line(image, (16, y), (48, y), 255, 5, cv2.LINE_AA)

    @staticmethod
    def _paint_more(image: np.ndarray) -> None:
        for y in (20, 32, 44):
            cv2.circle(image, (32, y), 3, 255, -1, cv2.LINE_AA)

    @staticmethod
    def _paint_check(image: np.ndarray) -> None:
        cv2.line(image, (16, 34), (28, 46), 255, 6, cv2.LINE_AA)
        cv2.line(image, (28, 46), (48, 20), 255, 6, cv2.LINE_AA)

    @staticmethod
    def _paint_plus(image: np.ndarray) -> None:
        cv2.line(image, (32, 16), (32, 48), 255, 6, cv2.LINE_AA)
        cv2.line(image, (16, 32), (48, 32), 255, 6, cv2.LINE_AA)

    @staticmethod
    def _paint_search(image: np.ndarray) -> None:
        cv2.circle(image, (28, 28), 12, 255, 5, cv2.LINE_AA)
        cv2.line(image, (37, 37), (49, 49), 255, 6, cv2.LINE_AA)

    @staticmethod
    def _paint_settings(image: np.ndarray) -> None:
        cv2.circle(image, (32, 32), 11, 255, 5, cv2.LINE_AA)
        for angle in range(0, 360, 45):
            rad = np.deg2rad(angle)
            x1 = int(32 + np.cos(rad) * 16)
            y1 = int(32 + np.sin(rad) * 16)
            x2 = int(32 + np.cos(rad) * 24)
            y2 = int(32 + np.sin(rad) * 24)
            cv2.line(image, (x1, y1), (x2, y2), 255, 4, cv2.LINE_AA)

    def remember(self, label: str, image_path: str | Path, *,
                 center: tuple[int, int] | None = None,
                 half_size: int = 32) -> str:
        image = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
        if image is None:
            return ""
        height, width = image.shape[:2]
        if center is None:
            center = (width // 2, height // 2)
        left = max(0, int(center[0]) - int(half_size))
        top = max(0, int(center[1]) - int(half_size))
        right = min(width, int(center[0]) + int(half_size))
        bottom = min(height, int(center[1]) + int(half_size))
        if right - left < 8 or bottom - top < 8:
            return ""
        crop = image[top:bottom, left:right]
        if crop.size:
            _threshold, binary = cv2.threshold(
                crop, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            points = cv2.findNonZero(binary)
            if points is not None:
                bx, by, bw, bh = cv2.boundingRect(points)
                pad = 2
                bx0 = max(0, bx - pad)
                by0 = max(0, by - pad)
                bx1 = min(crop.shape[1], bx + bw + pad)
                by1 = min(crop.shape[0], by + bh + pad)
                if bx1 - bx0 >= 8 and by1 - by0 >= 8:
                    crop = crop[by0:by1, bx0:bx1]
        target = self.path / f"{_safe(label)}~{uuid.uuid4().hex[:8]}.png"
        cv2.imwrite(str(target), crop)
        templates = sorted(self.path.glob(f"{_safe(label)}~*.png"),
                           key=lambda item: item.stat().st_mtime)
        for stale in templates[:-self.max_per_label]:
            try:
                stale.unlink()
            except OSError:
                pass
        return str(target)

    def candidates(self, image_path: str | Path, width: int, height: int, *,
                   min_score: float = 0.82, limit: int = 8) -> list[dict]:
        image = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
        if image is None or not width or not height:
            return []
        source_h, source_w = image.shape[:2]
        # Match on a bounded working copy: a 3048x2032 game frame with dozens
        # of templates would otherwise spend most of a control tick in cv2.
        work_width = min(source_w, 900)
        work_height = max(1, int(source_h * work_width / max(1, source_w)))
        working = cv2.resize(image, (work_width, work_height))
        base_scale = work_width / max(1, source_w)
        found: list[tuple[float, str, int, int]] = []
        for template_path in sorted(self.path.glob("*~*.png")):
            label = template_path.name.split("~", 1)[0]
            template = cv2.imread(str(template_path), cv2.IMREAD_GRAYSCALE)
            if template is None or template.size == 0:
                continue
            for factor in (0.7, 0.85, 1.0, 1.15, 1.3):
                scale = base_scale * factor
                scaled = cv2.resize(template, None, fx=scale, fy=scale)
                if (scaled.shape[0] > work_height or scaled.shape[1] > work_width
                        or scaled.shape[0] < 6 or scaled.shape[1] < 6):
                    continue
                response = cv2.matchTemplate(working, scaled, cv2.TM_CCOEFF_NORMED)
                _min, score, _min_loc, max_loc = cv2.minMaxLoc(response)
                if score >= min_score:
                    cx = max_loc[0] + scaled.shape[1] // 2
                    cy = max_loc[1] + scaled.shape[0] // 2
                    found.append((float(score), label, cx, cy))
        found.sort(reverse=True)
        result = []
        for score, label, cx, cy in found:
            if any(abs(cx - item["x"]) < 28 and abs(cy - item["y"]) < 28
                   for item in result):
                continue
            result.append({
                "label": label, "score": round(score, 3),
                "x": int(cx * width / max(1, work_width)),
                "y": int(cy * height / max(1, work_height))})
            if len(result) >= limit:
                break
        return result
