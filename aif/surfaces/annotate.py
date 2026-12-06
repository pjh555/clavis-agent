"""L3.5 surface: annotate a document/window in real time.

The shell captures the focused output, OCRs it with layout boxes, asks the model
for the most important lines, and returns screen-space rectangles.  A Quickshell
overlay draws them without stealing focus from the document.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..cognitive.base import ModelRequest


_BLOCK = re.compile(
    r"<｜ref｜>(?P<kind>[^<]*?)<｜/ref｜><｜box｜>\[\[(?P<x1>\d+),(?P<y1>\d+),"
    r"(?P<x2>\d+),(?P<y2>\d+)\]\]<｜/box｜>\s*(?P<text>.*?)(?=<｜ref｜>|$)",
    re.S)


def _clean(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"<[｜|][^｜|]*[｜|]>|\[\[[^\]]*\]\]", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def _blocks_are_usable(blocks: list[dict]) -> bool:
    """Reject OCR garbage that would produce misleading highlights."""
    if len(blocks) < 2:
        return False
    texts = [block["text"] for block in blocks]
    total = sum(len(text) for text in texts)
    if total < 40:
        return False
    if len(set(texts)) / len(texts) < 0.45:
        return False
    if len(blocks) < 8 and max(len(text) for text in texts) < 12:
        return False
    return True


def parse_blocks(raw: str) -> list[dict]:
    blocks = []
    for match in _BLOCK.finditer(str(raw or "")):
        x1 = int(match.group("x1"))
        y1 = int(match.group("y1"))
        x2 = int(match.group("x2"))
        y2 = int(match.group("y2"))
        if x2 <= x1 or y2 <= y1:
            continue
        if (x2 - x1) * (y2 - y1) > 850000:
            continue
        text = _clean(match.group("text"))
        if not text or text.lower() in ("image", "text"):
            continue
        lower = text.lower()
        if len(text) > 180 and ("<table" in lower or "<td" in lower or "</tr>" in lower):
            # WPS documents produced from HTML tables expose raw markup to OCR.
            # Highlighting a giant markup block is not useful to the reader.
            continue
        blocks.append({"text": text, "x1": x1, "y1": y1, "x2": x2, "y2": y2})
    return blocks


@dataclass
class DocumentAnnotator:
    capture: Callable[[str], dict]
    output_geometry: Callable[[], dict]
    ocr: Callable[[str, str], tuple[str, Any]]
    provider_getter: Callable[[], Any]
    prepare: Callable[[str], dict] | None = None
    max_blocks: int = 90
    max_points: int = 6

    def _parse_reply(self, reply: str, blocks: list[dict]) -> tuple[str, list[int]]:
        value = str(reply or "").strip()
        match = re.search(r"\{[\s\S]*\}", value)
        summary = ""
        indices: list[int] = []
        if match:
            try:
                data = json.loads(match.group(0))
                summary = str(data.get("summary") or "")
                raw = data.get("lines") or data.get("indices") or data.get("highlights") or []
                if isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, int):
                            indices.append(item)
                        elif isinstance(item, dict) and item.get("index") is not None:
                            try:
                                indices.append(int(item["index"]))
                            except (TypeError, ValueError):
                                pass
                        elif isinstance(item, str):
                            # Match a quoted snippet to its block.
                            for index, block in enumerate(blocks):
                                if item.strip() and item.strip() in block["text"]:
                                    indices.append(index)
                                    break
            except (ValueError, TypeError):
                pass
        if not summary:
            match_summary = re.search(r'"summary"\s*:\s*"((?:\\.|[^"\\])*)"', value, re.S)
            if match_summary:
                try:
                    summary = json.loads('"' + match_summary.group(1) + '"')
                except (ValueError, TypeError):
                    summary = match_summary.group(1)
            else:
                summary = value[:800]
        unique = []
        for index in indices:
            if 0 <= index < len(blocks) and index not in unique:
                unique.append(index)
        if not unique:
            ranked = sorted(range(len(blocks)), key=lambda index: len(blocks[index]["text"]),
                            reverse=True)
            unique = ranked[:min(3, self.max_points)]
        return summary, unique[:self.max_points]

    def annotate(self, goal: str = "", *, window_id: int = 0) -> dict:
        geometry = self.output_geometry() or {}
        if window_id:
            geometry = dict(geometry)
            geometry["window_id"] = window_id
        capture_geometry = ""
        width = int(geometry.get("width") or 0)
        height = int(geometry.get("height") or 0)
        origin_x = int(geometry.get("x") or 0)
        origin_y = int(geometry.get("y") or 0)
        if width > 0 and height > 0:
            capture_geometry = f"{width}x{height}+{origin_x}+{origin_y}"
        capture = self.capture(capture_geometry)
        if not capture.get("ok"):
            return {"ok": False, "error": str(capture.get("error") or "截图失败")}
        prepared = self.prepare(capture["path"]) if self.prepare else {}
        ocr_path = str(prepared.get("path") or capture["path"])
        fx = float(prepared.get("fx", 0) or 0)
        fy = float(prepared.get("fy", 0) or 0)
        fw = float(prepared.get("fw", 1) or 1)
        fh = float(prepared.get("fh", 1) or 1)
        blocks: list[dict] = []
        raw = ""
        for attempt in range(2):
            try:
                raw, pages = self.ocr(ocr_path, "rich_layout_recognition")
            except Exception as error:
                if attempt == 0:
                    continue
                return {"ok": False, "error": f"OCR 失败：{error}"}
            blocks = parse_blocks(raw)
            if not blocks and isinstance(pages, (list, tuple)):
                blocks = parse_blocks("\n".join(str(page) for page in pages))
            if _blocks_are_usable(blocks):
                break
        if not _blocks_are_usable(blocks):
            return {"ok": False, "error": "没有识别到清晰的文档文字，请放大页面后重试"}
        blocks = blocks[:self.max_blocks]
        numbered = "\n".join(f"[{index}] {block['text'][:400]}"
                             for index, block in enumerate(blocks))
        prompt = (f"Goal: {goal or '圈出文档中最重要的内容'}\n\n"
                  "Numbered OCR lines:\n" + numbered +
                  "\n\nChoose 3-6 lines that best answer the goal. Return JSON only: "
                  '{"summary": "one short sentence", "lines": [indices]}' +
                  "\nPrefer headings and short explanatory paragraphs. Avoid raw HTML/table " +
                  "markup and extremely long blocks.")
        system = ("You are a document reading copilot. Pick the most important visible lines. "
                  "Answer in the user's language. Do not invent line indices.")
        try:
            provider = self.provider_getter()
            if provider is None:
                return {"ok": False, "error": "没有可用的模型供应商"}
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": prompt}],
                system=system, max_tokens=500, temperature=0.1,
                options={"surface": "annotation"}))
        except Exception as error:
            return {"ok": False, "error": f"模型分析失败：{error}"}
        summary, indices = self._parse_reply(getattr(reply, "text", ""), blocks)
        if not summary.strip():
            summary = "；".join(blocks[index]["text"][:120] for index in indices[:3])[:400]
        if width <= 0:
            width = 1600
        if height <= 0:
            height = 900
        highlights = []
        for index in indices:
            block = blocks[index]
            x = origin_x + (fx + block["x1"] / 1000.0 * fw) * width
            y = origin_y + (fy + block["y1"] / 1000.0 * fh) * height
            w = (block["x2"] - block["x1"]) / 1000.0 * fw * width
            h = (block["y2"] - block["y1"]) / 1000.0 * fh * height
            highlights.append({
                "index": index,
                "text": block["text"],
                "x": round(x, 1), "y": round(y, 1),
                "width": round(w, 1), "height": round(h, 1),
            })
        screen_x = int(geometry.get("screen_x", origin_x) or 0)
        screen_y = int(geometry.get("screen_y", origin_y) or 0)
        screen_width = int(geometry.get("screen_width", width) or width)
        screen_height = int(geometry.get("screen_height", height) or height)
        return {
            "ok": True,
            "goal": goal,
            "summary": summary,
            "highlights": highlights,
            "screen": {"x": screen_x, "y": screen_y,
                       "width": screen_width, "height": screen_height,
                       "name": str(geometry.get("name") or "")},
            "capture": {"x": origin_x, "y": origin_y, "width": width, "height": height,
                        "crop": {"x": fx, "y": fy, "width": fw, "height": fh}},
            "image_path": ocr_path,
            "source_image_path": capture.get("path", ""),
            "engine": str(getattr(provider, "name", "model")),
            "revision": 0,
        }
