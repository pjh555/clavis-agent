"""Proactive desktop intent suggestions.

This is the local "what is the user probably about to do?" layer.  It runs on
selection/clipboard/window changes, never uploads content, and returns ranked
one-click proposals.  The model is only invoked *after* the user accepts one.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


_URL = re.compile(r"^https?://\S+$", re.I)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
_PATH = re.compile(r"^(?:~|/|\./)[^\n\r\t]{1,400}$")
_SECRET = re.compile(
    r"(password\s*[:=]|passwd\s*[:=]|api[_-]?key\s*[:=]|secret\s*[:=]|"
    r"token\s*[:=]|-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[A-Za-z0-9]{16,}|"
    r"ghp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{20,})", re.I)
_CODE = re.compile(
    r"(^|\n)\s*(def |class |import |from .+ import |function |const |let |var |"
    r"#include|public |private |fn |func |package |SELECT |INSERT |UPDATE )")
_ERROR = re.compile(
    r"(traceback|exception|error:|failed|failure|panic|segmentation|"
    r"cannot |could not|permission denied|not found|timeout|报错|错误|失败|异常)", re.I)
_JSON_START = re.compile(r"^[\{\[]")


def _proposal(action: str, label: str, icon: str, confidence: float,
              reason: str, **params: Any) -> dict:
    return {
        "action": action,
        "label": label,
        "icon": icon,
        "confidence": round(max(0.0, min(1.0, confidence)), 3),
        "reason": reason,
        "params": params,
    }


@dataclass
class IntentSuggestionService:
    target_language: str = "zh"
    threshold: float = 0.55

    def suggest(self, text: str, *, source: str = "selection", app: str = "",
                title: str = "", sensitivity: float | None = None,
                length: int = 0, multiline: bool = False) -> dict:
        value = str(text or "").strip()
        threshold = max(0.0, min(1.0, float(sensitivity if sensitivity is not None
                                          else self.threshold)))
        if not value or len(value) < 2 or len(value) > 20000:
            return {"ok": True, "source": source, "proposals": []}
        if _SECRET.search(value):
            return {"ok": True, "source": source, "secret": True, "proposals": []}
        app_lower = str(app or "").lower()
        title_lower = str(title or "").lower()
        proposals: list[dict] = []
        kind = "text"
        if _URL.match(value):
            kind = "url"
        elif _EMAIL.match(value):
            kind = "email"
        elif _PATH.match(value) and "\n" not in value:
            kind = "path"
        elif _JSON_START.match(value):
            kind = "json"
        elif _CODE.search(value):
            kind = "code"
        elif _ERROR.search(value):
            kind = "error"
        elif multiline or "\n" in value or len(value) > 160 or int(length or 0) > 160:
            kind = "long"

        if kind == "url":
            proposals += [
                _proposal("summarize_url", "总结网页", "summarize", 0.9,
                          "检测到网页链接，可以直接总结内容"),
                _proposal("open_url", "打开链接", "open_in_new", 0.72,
                          "这是一个可打开的 URL", url=value),
                _proposal("search", "搜索相关内容", "travel_explore", 0.5,
                          "可以围绕该链接搜索"),
            ]
        elif kind == "email":
            proposals += [
                _proposal("copy", "复制邮箱", "content_copy", 0.7, "检测到邮箱地址"),
            ]
        elif kind == "path":
            proposals += [
                _proposal("open", "打开路径", "folder_open", 0.85,
                          "检测到本地路径", paths=[value]),
                _proposal("summarize", "总结文件", "summarize", 0.7,
                          "可以分析路径指向的文件", files=[value]),
            ]
        elif kind == "json":
            proposals += [
                _proposal("explain", "解释 JSON", "school", 0.88,
                          "检测到 JSON 结构"),
                _proposal("format", "格式化 JSON", "data_object", 0.7,
                          "可以本地格式化并复制"),
                _proposal("summarize", "总结字段", "summarize", 0.55,
                          "可以总结字段含义"),
            ]
        elif kind == "code":
            proposals += [
                _proposal("explain", "解释代码", "school", 0.93,
                          "检测到代码片段"),
                _proposal("review", "检查问题", "bug_report", 0.74,
                          "可以让 AI 检查潜在问题"),
                _proposal("translate", "翻译注释", "translate", 0.45,
                          "可以翻译代码中的说明"),
            ]
        elif kind == "error":
            proposals += [
                _proposal("explain", "解释报错", "bug_report", 0.95,
                          "检测到错误/失败信息"),
                _proposal("fix", "给出修复建议", "build", 0.8,
                          "可以给出排查和修复步骤"),
            ]
        elif kind == "long":
            proposals += [
                _proposal("summarize", "总结内容", "summarize", 0.86,
                          "文本较长，总结通常最有用"),
                _proposal("translate", "翻译", "translate", 0.72,
                          "可以翻译成目标语言"),
                _proposal("explain", "解释要点", "school", 0.6,
                          "可以提取关键点"),
            ]
        else:
            proposals += [
                _proposal("translate", "翻译", "translate", 0.78,
                          "检测到选中文字"),
                _proposal("explain", "解释", "school", 0.6,
                          "可以解释这段文字"),
                _proposal("ask", "问 Agent", "smart_toy", 0.58,
                          "把这段文字交给 Agent"),
            ]

        # Application context boosts, not triggers.
        browser = any(token in app_lower or token in title_lower
                      for token in ("firefox", "chrome", "chromium", "browser", "edge", "webkit"))
        terminal = any(token in app_lower or token in title_lower
                       for token in ("terminal", "kitty", "alacritty", "wezterm", "foot", "luma", "shell"))
        editor = any(token in app_lower or token in title_lower
                     for token in ("code", "zed", "neovim", "nvim", "vim", "emacs", "kate", "gedit"))
        if browser and kind in ("url", "long") and not any(
                item["action"] == "summarize_app" for item in proposals):
            proposals.append(_proposal("summarize_app", "总结当前页面", "web", 0.86,
                                       "浏览器上下文 · 读取当前页面文字并总结"))
        for proposal in proposals:
            if browser and proposal["action"] in ("summarize", "summarize_url", "translate"):
                proposal["confidence"] = min(1.0, proposal["confidence"] + 0.08)
                proposal["reason"] = "浏览器上下文 · " + proposal["reason"]
            if terminal and proposal["action"] in ("explain", "fix"):
                proposal["confidence"] = min(1.0, proposal["confidence"] + 0.1)
                proposal["reason"] = "终端上下文 · " + proposal["reason"]
            if editor and proposal["action"] in ("explain", "review"):
                proposal["confidence"] = min(1.0, proposal["confidence"] + 0.1)
                proposal["reason"] = "编辑器上下文 · " + proposal["reason"]

        proposals = [item for item in proposals if item["confidence"] >= threshold]
        seen = set()
        unique = []
        for proposal in sorted(proposals, key=lambda item: item["confidence"], reverse=True):
            if proposal["action"] in seen:
                continue
            seen.add(proposal["action"])
            unique.append(proposal)
        return {
            "ok": True,
            "source": source,
            "kind": kind,
            "app": app,
            "title": title,
            "proposals": unique[:4],
        }
