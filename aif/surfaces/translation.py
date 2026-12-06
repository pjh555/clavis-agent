"""L4 surface: screen and text translation.

Translation is deliberately a *surface* rather than a chat turn: it must not
pollute the conversation history, it must be cacheable, and it must be usable
from a selection overlay with no model loop.  The service therefore talks to a
provider directly through the same ``ModelRequest`` contract used by L4.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from ..cognitive.base import ModelRequest, ProviderError


LANGUAGES: dict[str, str] = {
    "auto": "auto",
    "zh": "简体中文",
    "zh-cn": "简体中文",
    "zh-tw": "繁体中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
    "fr": "Français",
    "de": "Deutsch",
    "es": "Español",
    "ru": "Русский",
    "pt": "Português",
    "it": "Italiano",
    "ar": "العربية",
    "th": "ไทย",
    "vi": "Tiếng Việt",
    "id": "Bahasa Indonesia",
    "tr": "Türkçe",
    "nl": "Nederlands",
    "pl": "Polski",
}

_ALIASES: dict[str, str] = {
    "zh-cn": "zh", "zh-hans": "zh", "zh-sg": "zh",
    "chinese": "zh", "中文": "zh", "简体": "zh", "简体中文": "zh", "普通话": "zh",
    "繁体": "zh-tw", "繁體": "zh-tw", "繁体中文": "zh-tw", "繁體中文": "zh-tw",
    "english": "en", "英文": "en", "英语": "en", "英語": "en",
    "japanese": "ja", "日文": "ja", "日语": "ja", "日語": "ja",
    "korean": "ko", "韩文": "ko", "韩语": "ko", "韓語": "ko",
    "french": "fr", "法文": "fr", "法语": "fr",
    "german": "de", "德文": "de", "德语": "de",
    "spanish": "es", "西班牙文": "es", "西班牙语": "es",
    "russian": "ru", "俄文": "ru", "俄语": "ru",
    "portuguese": "pt", "葡萄牙语": "pt",
    "italian": "it", "意大利语": "it",
    "arabic": "ar", "阿拉伯语": "ar",
    "thai": "th", "泰语": "th",
    "vietnamese": "vi", "越南语": "vi",
    "indonesian": "id", "印尼语": "id",
    "turkish": "tr", "土耳其语": "tr",
    "dutch": "nl", "荷兰语": "nl",
    "polish": "pl", "波兰语": "pl",
}

_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_LATIN = re.compile(r"[A-Za-z]")

_TRANSLATE_SYSTEM = """You are a precise translation engine embedded in a desktop screen lens.
Rules:
1. Translate the user's text into {target}. The source language is {source}.
2. Output ONLY the translation. No preface, no explanation, no quotation marks.
3. Preserve line breaks, lists, numbers, URLs, code, and placeholders exactly.
4. Keep the tone natural for a desktop UI; do not add information.
5. If the text is already in the target language, return it unchanged.
"""


def normalize_language(value: str, default: str = "auto") -> str:
    raw = str(value or "").strip()
    if not raw:
        return default
    lowered = raw.lower().replace("_", "-")
    if lowered in _ALIASES:
        return _ALIASES[lowered]
    if lowered in LANGUAGES:
        return lowered
    base = lowered.split("-")[0]
    if base in LANGUAGES:
        return base
    return default


def language_name(value: str) -> str:
    code = normalize_language(value)
    return LANGUAGES.get(code, code)


def detect_language(text: str) -> str:
    value = str(text or "")
    cjk = len(_CJK.findall(value))
    latin = len(_LATIN.findall(value))
    if cjk and cjk >= latin // 4:
        if re.search(r"[\u3040-\u30ff]", value):
            return "ja"
        if re.search(r"[\uac00-\ud7af]", value):
            return "ko"
        return "zh"
    return "en" if latin else "auto"


def split_pages(pages: Any) -> str:
    """Join OCR pages while keeping paragraph boundaries."""
    if isinstance(pages, str):
        return pages.strip()
    chunks: list[str] = []
    for page in pages or []:
        if isinstance(page, Mapping):
            text = page.get("text") or page.get("content") or ""
        else:
            text = str(page or "")
        text = str(text).strip()
        if text:
            chunks.append(text)
    return "\n\n".join(chunks).strip()


def _clean_model_text(text: str) -> str:
    value = str(text or "").strip()
    if value.startswith("```") and value.endswith("```"):
        value = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", value)
        value = re.sub(r"\n?```$", "", value).strip()
    value = re.sub(r"^(翻译|译文|translation)\s*[：:]\s*", "", value, flags=re.I)
    return value.strip()


@dataclass
class TranslationService:
    """Translate text or an image with an injected model provider.

    ``provider_getter`` is a callable returning a provider (``ModelRouter`` is
    also accepted because it exposes ``complete``).  ``ocr`` is an optional
    callable ``(path, purpose) -> (text, pages)``.
    """

    provider_getter: Callable[[], Any]
    ocr: Callable[..., tuple[str, Any]] | None = None
    config_provider: Callable[[], dict] | None = None
    cache_size: int = 96
    _cache: dict[str, dict] = field(default_factory=dict, init=False)

    def _config(self) -> dict:
        if not self.config_provider:
            return {}
        try:
            return self.config_provider() or {}
        except Exception:
            return {}

    def _cache_key(self, text: str, source: str, target: str, style: str) -> str:
        raw = "\x1f".join((text, source, target, style))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _store(self, key: str, value: dict) -> dict:
        if self.cache_size > 0:
            if len(self._cache) >= self.cache_size:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = value
        return value

    def translate_text(self, text: str, *, target: str = "", source: str = "",
                       style: str = "natural", glossary: Mapping[str, str] | None = None) -> dict:
        value = str(text or "").strip()
        if not value:
            raise ValueError("没有可翻译的文本")
        cfg_root = self._config()
        cfg = cfg_root.get("translation") if isinstance(
            cfg_root.get("translation"), dict) else {}
        target_code = normalize_language(target or cfg.get("target_language") or "zh")
        source_code = normalize_language(source or cfg.get("source_language") or "auto")
        if source_code == "auto":
            source_code = detect_language(value)
        if source_code == target_code:
            return {"ok": True, "text": value, "source_text": value,
                    "source_language": source_code, "target_language": target_code,
                    "engine": "identity", "cached": True}
        style = str(style or cfg.get("style") or "natural")[:24]
        key = self._cache_key(value, source_code, target_code, style)
        cached = self._cache.get(key)
        if cached is not None:
            return {**cached, "cached": True}

        provider = self.provider_getter()
        if provider is None:
            raise ProviderError("没有可用的模型供应商")
        hints = ""
        if glossary:
            pairs = [f"{str(k)} => {str(v)}" for k, v in list(glossary.items())[:40]]
            hints = "\nGlossary (must be followed):\n" + "\n".join(pairs)
        system = _TRANSLATE_SYSTEM.format(target=language_name(target_code),
                                          source=language_name(source_code)) + hints
        max_tokens = max(256, min(8192, len(value) * 3 + 256))
        reply = provider.complete(ModelRequest(
            messages=[{"role": "user", "content": value}],
            system=system,
            max_tokens=max_tokens,
            temperature=0.1,
            options={"surface": "translation", "source": source_code, "target": target_code},
        ))
        result_text = _clean_model_text(getattr(reply, "text", "") or "")
        if not result_text:
            raise ProviderError("翻译服务没有返回文本")
        result = {
            "ok": True,
            "text": result_text,
            "source_text": value,
            "source_language": source_code,
            "target_language": target_code,
            "style": style,
            "engine": getattr(provider, "name", "model"),
            "model": getattr(reply, "model", ""),
            "usage": getattr(reply, "usage", {}) or {},
            "cached": False,
        }
        return self._store(key, result)

    def translate_image(self, path: str, *, target: str = "", source: str = "",
                        style: str = "natural", purpose: str = "text_recognition") -> dict:
        if self.ocr is None:
            raise ProviderError("OCR 服务不可用：当前供应商不支持或未配置 API Key")
        from pathlib import Path

        file = Path(str(path or "")).expanduser()
        if not file.is_file():
            raise ValueError("截图文件不存在")
        text, pages = self.ocr(str(file), purpose)
        if isinstance(pages, (list, tuple)):
            extracted = split_pages(pages) or str(text or "").strip()
        elif isinstance(pages, str):
            extracted = pages.strip() or str(text or "").strip()
        else:
            extracted = str(text or "").strip()
        if not extracted:
            raise ValueError("OCR 没有识别出文字")
        result = self.translate_text(extracted, target=target, source=source, style=style)
        result["ocr_text"] = extracted
        result["pages"] = pages if isinstance(pages, list) else []
        result["image_path"] = str(file)
        return result

    def clear_cache(self) -> None:
        self._cache.clear()
