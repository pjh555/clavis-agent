"""L4 surface: collaborative drafting for an open Office document.

The writing panel sends a mode, the user's instruction, the current selection
and a bounded excerpt of the visible document.  This service returns only the
text that should be inserted; the shell previews it and the Office surface
performs the actual edit at the caret/selection.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..cognitive.base import ModelRequest

MODES = ("continue", "rewrite", "polish", "expand", "outline", "custom")

_MODE_INSTRUCTIONS = {
    "continue": "Continue the document naturally from where it ends. Match its "
                "tone, terminology and formatting. Do not repeat the last paragraph.",
    "rewrite": "Rewrite the selected text so it is clearer and more natural while "
               "preserving every fact, number and name.",
    "polish": "Polish the selected text: improve flow, wording and punctuation, "
              "but keep its meaning and approximate length.",
    "expand": "Expand the selected text with concrete detail, keeping the same "
              "argument and voice. Do not invent facts or citations.",
    "outline": "Create a practical document outline with headings and short bullets. "
               "Base it on the document when one is provided; otherwise follow the instruction.",
    "custom": "Follow the user's instruction exactly and write text that can be "
              "inserted directly into the document.",
}


def _plain_text(value: str) -> str:
    """Keep insertion text readable even when the model echoes document markup."""
    text = str(value or "")
    text = re.sub(r"</t[dh]>\s*", "\t", text, flags=re.I)
    text = re.sub(r"</tr>\s*", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"(?m)^\s*#{1,6}\s*", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _strip_fence(value: str) -> str:
    text = str(value or "").strip()
    text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return _plain_text(text)


@dataclass
class WritingService:
    provider_getter: Callable[[], Any]

    def assist(self, instruction: str = "", *, mode: str = "continue",
               document: str = "", selection: str = "", title: str = "",
               target_language: str = "zh") -> dict:
        mode = str(mode or "continue").lower()
        if mode not in MODES:
            mode = "custom"
        user_instruction = str(instruction or "").strip()
        document_text = _plain_text(str(document or ""))[:14000]
        selected_text = _plain_text(str(selection or ""))[:10000]
        if mode in ("rewrite", "polish", "expand") and not selected_text:
            return {"ok": False, "error": "请先在文档中选中要处理的文字"}
        if not user_instruction and not document_text and not selected_text:
            return {"ok": False, "error": "请告诉我要写什么，或先打开一篇文档"}
        try:
            provider = self.provider_getter()
        except Exception as error:
            return {"ok": False, "error": str(error)}
        if provider is None:
            return {"ok": False, "error": "没有可用的模型供应商"}
        system = (
            "You are Clavis, a collaborative writing partner inside a desktop office "
            "application. Follow the mode and the user's instruction. Match the language "
            "of the document or instruction, preserve facts, names and numbers, and do not "
            "invent citations. Return only the final text to insert: plain text, no preface, "
            "no explanation, no HTML tags, no markdown headings or code fences."
        )
        sections = [f"Mode: {mode}", f"Mode guidance: {_MODE_INSTRUCTIONS[mode]}"]
        if title:
            sections.append("Document title: " + str(title)[:300])
        if user_instruction:
            sections.append("User instruction:\n" + user_instruction[:4000])
        if selected_text:
            sections.append("Selected text:\n" + selected_text)
        if document_text:
            sections.append("Visible document excerpt:\n" + document_text)
        sections.append("Return the insertion text only.")
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": "\n\n".join(sections)}],
                system=system, max_tokens=1800, temperature=0.35,
                options={"surface": "writing", "mode": mode,
                         "target": target_language, "thinking": "disabled"}))
        except Exception as error:
            return {"ok": False, "error": str(error)}
        text = _strip_fence(getattr(reply, "text", ""))
        if not text:
            return {"ok": False, "error": "模型没有返回可插入的文字"}
        return {"ok": True, "mode": mode, "text": text, "chars": len(text),
                "engine": str(getattr(provider, "name", "model"))}
