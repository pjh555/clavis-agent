"""L3.5 surface: analyze user-selected files.

The shell sends explicit absolute paths; this service extracts text locally
(PDF/Office/code/plain text), uses OCR for images, and only then asks the model
for a summary or translation.  No directory walking and no shell commands.
"""
from __future__ import annotations

import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..cognitive.base import ModelRequest

DOCUMENT_EXTENSIONS = {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".odt", ".odp", ".ods"}
_IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"}
_CODE = {".py", ".js", ".ts", ".tsx", ".jsx", ".qml", ".rs", ".go", ".java", ".c", ".cc",
         ".cpp", ".h", ".hpp", ".sh", ".bash", ".lua", ".php", ".rb", ".kt"}
_TEXT = {".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".xml", ".html", ".css"}
_AUDIO = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus"}
_VIDEO = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}


def classify(path: str, *, include_text: bool = True) -> str:
    """File analysis treats plain text as code. Action suggestions keep it generic."""
    suffix = Path(str(path or "")).suffix.lower()
    if suffix in DOCUMENT_EXTENSIONS:
        return "document"
    if suffix in _IMAGE:
        return "image"
    if suffix in _CODE or (include_text and suffix in _TEXT):
        return "code"
    if suffix in _AUDIO:
        return "audio"
    if suffix in _VIDEO:
        return "video"
    return "file"


def clean_ocr_text(text: str) -> str:
    value = str(text or "")
    value = re.sub(r"<[｜|]ref[｜|]>.*?<[｜|]/ref[｜|]>", " ", value, flags=re.S)
    value = re.sub(r"<[｜|]box[｜|]>.*?<[｜|]/box[｜|]>", " ", value, flags=re.S)
    value = re.sub(r"<[｜|][^｜|]*[｜|]>|\[\[[^\]]*\]\]", " ", value)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n\s*\n+", "\n\n", value)
    return value.strip()


def _truncate(text: str, limit: int = 60000) -> str:
    value = str(text or "")
    return value[:limit]


@dataclass
class FileAnalysisService:
    extract_text: Callable[[str], str]
    ocr: Callable[[str, str], tuple[str, Any]] | None = None
    provider_getter: Callable[[], Any] | None = None
    translate: Callable[[str, str], str] | None = None
    max_files: int = 8
    max_bytes: int = 20 * 1024 * 1024

    def _read(self, path: Path) -> tuple[str, str]:
        kind = classify(str(path))
        if kind == "document":
            return kind, _truncate(self.extract_text(str(path)))
        if kind == "image":
            if self.ocr is None:
                return kind, ""
            text, pages = self.ocr(str(path), "text_recognition")
            if isinstance(pages, (list, tuple)):
                joined = "\n\n".join(
                    str(page.get("text") if isinstance(page, dict) else page or "")
                    for page in pages).strip()
                return kind, _truncate(clean_ocr_text(joined or text))
            return kind, _truncate(clean_ocr_text(str(pages or text)))
        if kind == "audio" or kind == "video":
            return kind, ""
        data = path.read_bytes()[:self.max_bytes]
        return kind, _truncate(data.decode("utf-8", "replace"))

    def _summary(self, combined: str, target: str, action: str = "summarize") -> tuple[str, str]:
        if self.provider_getter is None:
            return "", ""
        try:
            provider = self.provider_getter()
        except Exception:
            return "", ""
        if provider is None:
            return "", ""
        if action == "explain":
            system = ("Explain this document in a desktop shell: what it is, its structure and "
                      "the key details. 1-3 short paragraphs or up to 6 points. Answer in the "
                      "user's language. Do not invent facts.")
        else:
            system = ("You are a document analyst in a desktop shell. Give a compact, useful "
                      "summary: 1 short overview plus up to 5 key points. Answer in the user's "
                      "language. Preserve names, numbers and dates. Output plain text, no JSON.")
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": combined[:24000]}],
                system=system, max_tokens=1600, temperature=0.2,
                options={"surface": "files", "target": target, "thinking": "disabled"}))
        except Exception:
            return "", ""
        return str(getattr(reply, "text", "") or "").strip(), str(
            getattr(provider, "name", "model"))

    def analyze(self, paths: list[str], *, action: str = "summarize",
                target_language: str = "zh") -> dict:
        action = str(action or "summarize").lower()
        if action not in ("summarize", "extract", "translate", "describe", "explain"):
            return {"ok": False, "error": "未知的文件操作"}
        requested = [str(item) for item in (paths or []) if str(item).strip()]
        if not requested:
            return {"ok": False, "error": "没有选择文件"}
        if len(requested) > self.max_files:
            return {"ok": False, "error": f"一次最多分析 {self.max_files} 个文件"}
        results: list[dict] = []
        combined_parts: list[str] = []
        for raw in requested[:self.max_files]:
            path = Path(raw).expanduser()
            if not path.is_file():
                results.append({"path": str(path), "name": path.name, "kind": "missing",
                                "error": "文件不存在"})
                continue
            try:
                size = path.stat().st_size
            except OSError as error:
                results.append({"path": str(path), "name": path.name, "error": str(error)})
                continue
            if size > self.max_bytes:
                results.append({"path": str(path), "name": path.name, "kind": "too-large",
                                "error": "文件超过 20MB"})
                continue
            kind, text = self._read(path)
            item = {
                "path": str(path),
                "name": path.name,
                "kind": kind,
                "mime": mimetypes.guess_type(path.name)[0] or "",
                "bytes": size,
                "text": _truncate(text),
                "chars": len(text),
            }
            if action == "translate" and text and self.translate is not None:
                try:
                    item["translation"] = self.translate(text, target_language)
                except Exception as error:
                    item["translation_error"] = str(error)[:300]
            results.append(item)
            if text:
                combined_parts.append(f"### {path.name}\n{text[:12000]}")
        combined = "\n\n".join(combined_parts)
        summary = ""
        engine = ""
        if not combined:
            return {
                "ok": True, "action": action, "results": results,
                "summary": "选中的文件没有可提取的文字（图片需要 OCR，音视频需要转写）。",
                "text": "", "engine": "",
            }
        if action in ("summarize", "describe", "explain"):
            summary, engine = self._summary(combined, target_language, action)
            if not summary:
                summary = combined[:4000]
        elif action == "extract":
            summary = ""
        elif action == "translate":
            summary = "\n\n".join(str(item.get("translation") or "") for item in results).strip()
        return {
            "ok": True,
            "action": action,
            "results": results,
            "summary": summary,
            "text": combined[:60000],
            "engine": engine,
        }
