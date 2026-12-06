"""L7 - Feedback routing.

The same result is rendered differently on a desktop panel, an XR headset or a
headless service.  The router owns that choice and keeps the cognitive runtime
free of terminal assumptions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from .protocol import (
    Artifact, Citation, Feedback, FeedbackChannel, TerminalKind, new_id,
)


class FeedbackRouter:
    def __init__(self, config_provider: Callable[[], dict] | None = None,
                 tts: Callable[[str, dict], dict] | None = None):
        self.config_provider = config_provider or (lambda: {})
        self.tts = tts

    def _config(self) -> dict:
        try:
            return self.config_provider() or {}
        except Exception:
            return {}

    def choose_channel(self, terminal: TerminalKind, *, voice_enabled: bool = False,
                       modality_voice: bool = False) -> FeedbackChannel:
        if terminal in (TerminalKind.XR, TerminalKind.AUTOMOTIVE, TerminalKind.ROBOTICS):
            return FeedbackChannel.SPEECH
        if terminal is TerminalKind.HEADLESS:
            return FeedbackChannel.TEXT
        if voice_enabled and modality_voice:
            return FeedbackChannel.SPEECH
        return FeedbackChannel.TEXT

    def build(self, text: str, *, terminal: TerminalKind = TerminalKind.DESKTOP,
              citations: Iterable[Mapping[str, Any] | Citation] = (),
              artifacts: Iterable[Mapping[str, Any] | Artifact] = (),
              actions: Iterable[Mapping[str, Any]] = (),
              severity: str = "info", speech: bool = False,
              meta: Mapping[str, Any] | None = None) -> Feedback:
        voice_cfg = self._config().get("voice") if isinstance(self._config().get("voice"), dict) else {}
        channel = self.choose_channel(terminal,
                                      voice_enabled=voice_cfg.get("enabled") is not False,
                                      modality_voice=speech)
        parsed_citations = []
        for item in citations or []:
            if isinstance(item, Citation):
                parsed_citations.append(item)
            elif isinstance(item, Mapping):
                parsed_citations.append(Citation(
                    url=str(item.get("url") or ""), title=str(item.get("title") or ""),
                    snippet=str(item.get("snippet") or ""),
                    cited_text=str(item.get("cited_text") or ""),
                ))
        parsed_artifacts = []
        for item in artifacts or []:
            if isinstance(item, Artifact):
                parsed_artifacts.append(item)
            elif isinstance(item, Mapping):
                parsed_artifacts.append(Artifact(
                    path=str(item.get("path") or ""), name=str(item.get("name") or ""),
                    kind=str(item.get("kind") or ""), mime=str(item.get("mime") or ""),
                    size=int(item.get("size") or 0), preview=dict(item.get("preview") or {}),
                ))
        return Feedback(
            channel=channel, text=text, speech_text=self.speech_text(text),
            citations=parsed_citations, artifacts=parsed_artifacts,
            actions=list(actions or []), severity=severity, terminal=terminal,
            meta=dict(meta or {}),
        )

    def speak(self, text: str, config: dict | None = None) -> dict:
        if not self.tts:
            return {"ok": False, "error": "没有可用的语音合成后端"}
        cleaned = self.speech_text(text)
        if not cleaned:
            return {"ok": False, "error": "没有可朗读的文本"}
        try:
            return self.tts(cleaned, config or self._config()) or {"ok": False,
                                                                 "error": "语音合成失败"}
        except Exception as error:
            return {"ok": False, "error": str(error)}

    @staticmethod
    def speech_text(text: str) -> str:
        """Strip markdown/citation noise before TTS."""
        text = re.sub(r"```.*?```", " 代码省略 ", text or "", flags=re.S)
        text = re.sub(r"`([^`]*)`", r"\1", text)
        text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
        text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
        text = re.sub(r"\*\*?|__?|~~|#{1,6}\s*", " ", text)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:1200]
