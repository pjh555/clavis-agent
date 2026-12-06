"""L3.5 surface: clipboard insight.

Clipboard content is often a URL, a shell command, a code fragment or a secret.
The analyzer classifies it locally first, refuses to send likely secrets to a
model, and only then asks for a short explanation.  This keeps the feature
useful with no API key and avoids leaking credentials.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..cognitive.base import ModelRequest


_URL = re.compile(r"^https?://\S+$", re.I)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
_HEX_COLOR = re.compile(r"^#(?:[0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$", re.I)
_PATH = re.compile(r"^(?:~|/|\./)[^\n\r\t]{1,400}$")
_SECRET = re.compile(
    r"(password\s*[:=]|passwd\s*[:=]|api[_-]?key\s*[:=]|secret\s*[:=]|"
    r"token\s*[:=]|-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[A-Za-z0-9]{16,}|"
    r"ghp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{20,})", re.I)
_CODE = re.compile(
    r"(^|\n)\s*(def |class |import |from .+ import |function |const |let |var |"
    r"#include|public |private |fn |func |package |SELECT |INSERT |UPDATE )")


def detect_kind(text: str) -> str:
    value = str(text or "").strip()
    if not value:
        return "empty"
    if _URL.match(value):
        return "url"
    if _EMAIL.match(value):
        return "email"
    if _HEX_COLOR.match(value):
        return "color"
    if _PATH.match(value) and "\n" not in value:
        return "path"
    if value.startswith(("{", "[")):
        try:
            json.loads(value)
            return "json"
        except ValueError:
            pass
    if _CODE.search(value):
        return "code"
    if "\n" in value:
        return "multiline"
    return "text"


def is_secret(text: str) -> bool:
    return bool(_SECRET.search(str(text or "")))


@dataclass
class ClipboardAnalyzer:
    provider_getter: Callable[[], Any] | None = None
    config_provider: Callable[[], dict] | None = None
    max_chars: int = 6000

    def _local_summary(self, kind: str, text: str) -> str:
        lines = text.count("\n") + 1
        if kind == "url":
            return "这是一个网页链接，可以打开、总结或让 Agent 读取。"
        if kind == "email":
            return "这是一个邮箱地址，可以写邮件或复制。"
        if kind == "path":
            return "这是一个本地路径，可以打开所在位置或让 Agent 读取。"
        if kind == "json":
            return f"检测到 JSON，共 {lines} 行、{len(text)} 个字符，可以格式化或解释字段。"
        if kind == "code":
            return f"检测到代码片段，共 {lines} 行，可以解释、翻译注释或让 Agent 修改。"
        if kind == "color":
            return "这是一个颜色值，可以复制或用于主题/设计。"
        if lines > 3:
            return f"这是一段多行文本，共 {lines} 行、{len(text)} 个字符。"
        return "这是一段文本，可以翻译、总结或让 Agent 继续处理。"

    def _actions(self, kind: str, text: str) -> list[dict]:
        actions: list[dict] = []
        if kind == "url":
            actions += [
                {"type": "open_url", "label": "打开链接", "url": text},
                {"type": "search_web", "label": "搜索网页", "query": text},
                {"type": "ask", "label": "总结网页", "query": f"总结这个网页：{text}"},
            ]
        elif kind == "email":
            actions += [
                {"type": "open_url", "label": "写邮件", "url": "mailto:" + text},
                {"type": "copy", "label": "复制邮箱", "text": text},
            ]
        elif kind == "path":
            actions += [
                {"type": "open_path", "label": "打开路径", "path": text},
                {"type": "ask", "label": "解释文件", "query": f"解释这个文件或路径：{text}"},
            ]
        elif kind == "json":
            actions += [
                {"type": "ask", "label": "解释 JSON", "query": "解释这段 JSON 的字段和结构：" + text[:2000]},
                {"type": "copy", "label": "复制格式化 JSON", "text": self._pretty_json(text)},
            ]
        elif kind == "code":
            actions += [
                {"type": "ask", "label": "解释代码", "query": "解释这段代码并指出潜在问题：" + text[:4000]},
                {"type": "ask", "label": "改进代码", "query": "改进这段代码并给出修改后的版本：" + text[:4000]},
            ]
        else:
            actions += [
                {"type": "translate", "label": "翻译", "text": text},
                {"type": "ask", "label": "总结", "query": "总结这段内容，并给出关键点：" + text[:4000]},
            ]
        actions.append({"type": "copy", "label": "复制原文", "text": text})
        return actions[:5]

    @staticmethod
    def _pretty_json(text: str) -> str:
        try:
            return json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except ValueError:
            return text

    def _ai_summary(self, kind: str, text: str) -> tuple[str, str]:
        if self.provider_getter is None:
            return "", ""
        try:
            provider = self.provider_getter()
        except Exception:
            return "", ""
        if provider is None:
            return "", ""
        system = ("You are a clipboard analyst in a desktop shell. "
                  "In 1-3 short sentences, say what the content is and the single most useful "
                  "next action. Answer in the user's language. Do not repeat the whole content. "
                  "Do not invent facts.")
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": f"Kind: {kind}\nContent:\n{text[:self.max_chars]}"}],
                system=system, max_tokens=220, temperature=0.2,
                options={"surface": "clipboard"}))
        except Exception:
            return "", ""
        return str(getattr(reply, "text", "") or "").strip(), str(
            getattr(provider, "name", "model"))

    def analyze(self, text: str) -> dict:
        value = str(text or "")
        if not value.strip():
            return {"ok": False, "error": "剪贴板为空"}
        kind = detect_kind(value)
        secret = is_secret(value)
        summary = ""
        engine = ""
        if not secret:
            summary, engine = self._ai_summary(kind, value)
        if not summary:
            summary = self._local_summary(kind, value)
        metadata = {
            "kind": kind,
            "characters": len(value),
            "lines": value.count("\n") + 1,
            "secret": secret,
            "preview": value[:280],
        }
        return {
            "ok": True,
            "kind": kind,
            "summary": summary,
            "engine": engine,
            "secret": secret,
            "metadata": metadata,
            "actions": self._actions(kind, value),
            "text": value[:20000],
        }
