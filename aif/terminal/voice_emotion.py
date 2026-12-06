"""Cheap text-side emotion hint for synthesized speech.

This is not audio emotion recognition.  It only lets the UI choose a matching
expression for the text being spoken.
"""
from __future__ import annotations

import re

_LEXICON = {
    "happy": ("太好了", "开心", "恭喜", "成功", "喜欢", "太棒", "happy", "great", "nice"),
    "concerned": ("小心", "注意", "失败", "错误", "风险", "警告", "抱歉", "warning", "error", "careful"),
    "focused": ("步骤", "接下来", "执行", "检查", "确认", "step", "next", "verify"),
    "curious": ("要不要", "试试", "也许", "可以", "想知道", "maybe", "could", "wonder"),
}


def classify(text: str) -> dict:
    value = str(text or "").casefold()
    best, hits = "neutral", []
    for emotion, words in _LEXICON.items():
        found = [word for word in words if word in value]
        if len(found) > len(hits):
            best, hits = emotion, found
    return {"emotion": best, "confidence": min(0.9, 0.4 + 0.12 * len(hits)),
            "evidence": hits[:4]}
