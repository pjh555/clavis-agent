"""L4 surface: image understanding via a vision-capable provider.

Falls back to OCR when the configured model has no vision capability, so the
same action still returns useful text for screenshots and documents.
"""
import base64
import re
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..cognitive.base import ModelRequest


def _clean_ocr(text: str) -> str:
    value = str(text or "")
    value = re.sub(r"<[｜|]ref[｜|]>.*?<[｜|]/ref[｜|]>", " ", value)
    value = re.sub(r"<[｜|]box[｜|]>.*?<[｜|]/box[｜|]>", " ", value)
    value = re.sub(r"<[｜|][^｜|]*[｜|]>|\[\[[^\]]*\]\]", " ", value)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n\s*\n+", "\n\n", value)
    return value.strip()


@dataclass
class ImageAnalysisService:
    provider_getter: Callable[[], Any]
    ocr: Callable[[str, str], tuple[str, Any]] | None = None
    max_bytes: int = 20 * 1024 * 1024

    def _provider(self):
        try:
            provider = self.provider_getter()
        except Exception as error:
            raise RuntimeError(str(error))
        if provider is None:
            raise RuntimeError("没有可用的模型供应商")
        return provider

    def analyze(self, path: str, *, prompt: str = "") -> dict:
        file = Path(str(path or "")).expanduser()
        if not file.is_file():
            return {"ok": False, "error": "图片不存在"}
        size = file.stat().st_size
        if size > self.max_bytes:
            return {"ok": False, "error": "图片超过 20MB"}
        mime = mimetypes.guess_type(file.name)[0] or "image/png"
        if not mime.startswith("image/"):
            return {"ok": False, "error": "不是图片文件"}
        question = str(prompt or "").strip() or (
            "Describe this image for a desktop user. Say what it is, read any visible "
            "text, and point out the most important details. Answer in the user's language.")
        try:
            provider = self._provider()
            caps = provider.capabilities()
        except Exception as error:
            return {"ok": False, "error": str(error)}
        if not getattr(caps, "vision", False):
            if self.ocr is None:
                return {"ok": False, "error": "当前模型不支持视觉，且 OCR 不可用"}
            try:
                text, pages = self.ocr(str(file), "rich_layout_recognition")
            except Exception as error:
                return {"ok": False, "error": f"OCR 失败：{error}"}
            joined = str(text or "")
            if not joined and isinstance(pages, (list, tuple)):
                joined = "\n".join(
                    str(page.get("text") if isinstance(page, dict) else page or "")
                    for page in pages).strip()
            if not joined.strip():
                return {"ok": False, "error": "当前模型不支持视觉，图片中没有可识别文字"}
            return {"ok": True, "text": _clean_ocr(joined), "engine": "ocr",
                    "vision": False, "ocr_text": _clean_ocr(joined)}
        encoded = base64.b64encode(file.read_bytes()).decode("ascii")
        try:
            reply = provider.complete(ModelRequest(
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {"type": "image_url",
                         "image_url": {"url": f"data:{mime};base64,{encoded}"}},
                    ],
                }],
                max_tokens=900, temperature=0.2,
                options={"surface": "vision"}))
        except Exception as error:
            if self.ocr is not None:
                try:
                    text, pages = self.ocr(str(file), "rich_layout_recognition")
                    joined = str(text or "")
                    if not joined and isinstance(pages, (list, tuple)):
                        joined = "\n".join(
                            str(page.get("text") if isinstance(page, dict) else page or "")
                            for page in pages).strip()
                    if joined.strip():
                        return {"ok": True, "text": _clean_ocr(joined), "engine": "ocr",
                                "vision": False, "ocr_text": joined.strip(),
                                "vision_error": str(error)[:200]}
                except Exception:
                    pass
            return {"ok": False, "error": f"视觉分析失败：{error}"}
        result = str(getattr(reply, "text", "") or "").strip()
        if not result and self.ocr is not None:
            try:
                text, pages = self.ocr(str(file), "rich_layout_recognition")
                joined = str(text or "")
                if not joined and isinstance(pages, (list, tuple)):
                    joined = "\n".join(
                        str(page.get("text") if isinstance(page, dict) else page or "")
                        for page in pages).strip()
                if joined.strip():
                    return {"ok": True, "text": _clean_ocr(joined), "engine": "ocr",
                            "vision": False, "ocr_text": joined.strip()}
            except Exception:
                pass
        if not result:
            return {"ok": False, "error": "模型没有返回图片描述，且没有可识别的文字"}
        return {"ok": True, "text": result,
                "engine": str(getattr(provider, "name", "model")),
                "vision": True, "image_path": str(file)}
