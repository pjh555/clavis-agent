"""Local image grounding for small glyph controls such as a modal close X."""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np


def find_close_icon(path: str | Path, width: int, height: int,
                    *, region: float = 0.35) -> dict | None:
    image = cv2.imread(str(path))
    if image is None:
        return None
    h, w = image.shape[:2]
    crop = image[0:int(h * region), int(w * (1 - region)):]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    mask = (gray > 185).astype("uint8") * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, 8)
    # Text glyphs such as the "x" in a username are too small to be a modal
    # close control on a high-density screen.
    min_side = max(16, int(min(width, height) * 0.018))
    best = None
    for index in range(1, count):
        x, y, bw, bh, area = (int(value) for value in stats[index])
        if area < 30 or bw < min_side or bh < min_side or bw > 220 or bh > 220:
            continue
        aspect = bw / max(1, bh)
        if not 0.55 <= aspect <= 1.8:
            continue
        component = (labels[y:y + bh, x:x + bw] == index).astype("uint8")
        diagonal = np.zeros((bh, bw), dtype="uint8")
        thickness = max(2, min(bw, bh) // 8)
        cv2.line(diagonal, (0, 0), (bw - 1, bh - 1), 255, thickness)
        cv2.line(diagonal, (bw - 1, 0), (0, bh - 1), 255, thickness)
        intersection = int(np.logical_and(component > 0, diagonal > 0).sum())
        union = int(np.logical_or(component > 0, diagonal > 0).sum())
        pixels = int((component > 0).sum())
        if not union or not pixels:
            continue
        overlap = intersection / union
        coverage = intersection / pixels
        # A close X consists of two diagonal strokes.  A download arrow or a
        # random geometric glyph does not cover both diagonals.
        if overlap < 0.48 or coverage < 0.55:
            continue
        score = area * overlap
        if best is None or score > best[0]:
            best = (score, x + bw / 2, y + bh / 2)
    if best is None:
        return None
    sx = width / max(1, w)
    sy = height / max(1, h)
    offset_x = int(w * (1 - region))
    return {"x": int((offset_x + best[1]) * sx), "y": int(best[2] * sy),
            "score": round(float(best[0]), 1)}


def image_is_blank(path: str | Path, *, threshold: float = 5.0) -> bool:
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        return True
    return float(image.std()) < float(threshold)


def has_close_icon(path: str | Path) -> bool:
    image = cv2.imread(str(path))
    if image is None:
        return False
    height, width = image.shape[:2]
    return find_close_icon(path, width, height) is not None


def image_diff_ratio(before: str | Path, after: str | Path,
                     *, region: tuple[float, float, float, float] | None = None,
                     threshold: int = 12) -> float:
    """Fraction of pixels that changed between two screenshots.

    ``region`` is normalized ``(x1, y1, x2, y2)``.  The comparison is local and
    cheap, which is what makes a fast control loop possible without OCR.
    """
    first = cv2.imread(str(before), cv2.IMREAD_GRAYSCALE)
    second = cv2.imread(str(after), cv2.IMREAD_GRAYSCALE)
    if first is None or second is None:
        return 0.0
    if second.shape != first.shape:
        second = cv2.resize(second, (first.shape[1], first.shape[0]))
    height, width = first.shape[:2]
    if region is not None:
        x1, y1, x2, y2 = region
        left, right = int(width * x1), int(width * x2)
        top, bottom = int(height * y1), int(height * y2)
        first = first[top:bottom, left:right]
        second = second[top:bottom, left:right]
    if first.size == 0:
        return 0.0
    diff = cv2.absdiff(first, second)
    return float((diff > threshold).sum()) / float(first.size)
