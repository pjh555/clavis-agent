"""L4 surface: short text transformations used by the unified action chooser."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..cognitive.base import ModelRequest

_PROMPTS = {
    "summarize": "Summarize the content in 1 short overview plus up to 5 bullet points. "
                 "Preserve names, numbers and dates. Answer in the user's language.",
    "explain": "Explain the content clearly and concisely for a desktop user. "
               "Point out anything surprising or risky. Answer in the user's language.",
    "rewrite": "Rewrite the content to be clearer and more natural while preserving meaning. "
               "Return only the rewritten text.",
    "describe": "Describe what this text is and its purpose in 1-3 sentences. "
                "Answer in the user's language.",
    "review": "Review this content for bugs, risks or inconsistencies. List the most "
              "important findings, then a concrete fix. Answer in the user's language.",
    "fix": "Explain the likely cause and give concrete steps to fix it. "
           "Answer in the user's language.",
}


@dataclass
class TextAnalysisService:
    provider_getter: Callable[[], Any]
    translate: Callable[[str, str], str] | None = None

    def analyze(self, text: str, *, action: str = "summarize",
                target_language: str = "zh") -> dict:
        value = str(text or "").strip()
        action = str(action or "summarize").lower()
        if not value:
            return {"ok": False, "error": "没有可分析的文本"}
        if action == "translate":
            if self.translate is None:
                return {"ok": False, "error": "翻译服务不可用"}
            try:
                return {"ok": True, "action": "translate",
                        "text": self.translate(value, target_language),
                        "engine": "translation"}
            except Exception as error:
                return {"ok": False, "error": str(error)}
        system = _PROMPTS.get(action, _PROMPTS["summarize"])
        try:
            provider = self.provider_getter()
        except Exception as error:
            return {"ok": False, "error": str(error)}
        if provider is None:
            return {"ok": False, "error": "没有可用的模型供应商"}
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": value[:16000]}],
                system=system, max_tokens=1400, temperature=0.2,
                options={"surface": "text-action", "action": action,
                         "thinking": "disabled"}))
        except Exception as error:
            return {"ok": False, "error": str(error)}
        result = str(getattr(reply, "text", "") or "").strip()
        if not result:
            return {"ok": False, "error": "模型没有返回结果"}
        return {"ok": True, "action": action, "text": result,
                "engine": str(getattr(provider, "name", "model"))}
