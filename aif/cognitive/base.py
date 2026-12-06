"""L4 - Model-independent provider contract."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, body: str = "",
                 retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.body = body
        self.retryable = retryable


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass
class ModelRequest:
    messages: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    system: str = ""
    max_tokens: int = 2048
    temperature: float = 0.3
    style: str = ""
    model: str = ""
    options: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelReply:
    text: str = ""
    reasoning_content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    raw_assistant: dict[str, Any] = field(default_factory=dict)
    finish_reason: str = ""
    server_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    annotations: list[dict[str, Any]] = field(default_factory=list)
    refused: bool = False
    title: str = ""
    model: str = ""
    style: str = ""

    @property
    def has_tools(self) -> bool:
        return bool(self.tool_calls)

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "reasoning_content": self.reasoning_content,
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "usage": self.usage,
            "finish_reason": self.finish_reason,
            "server_tool_calls": self.server_tool_calls,
            "citations": self.citations,
            "refused": self.refused,
            "title": self.title,
            "model": self.model,
            "style": self.style,
        }


@dataclass
class ProviderCapabilities:
    styles: list[str] = field(default_factory=lambda: ["chat"])
    tool_calling: bool = True
    vision: bool = False
    reasoning: bool = False
    server_tools: list[str] = field(default_factory=list)
    files: bool = False
    ocr: bool = False
    asr: bool = False
    tts: bool = False
    responses_previous_id: bool = False
    streaming: bool = False

    def to_dict(self) -> dict:
        return {
            "styles": list(self.styles), "tool_calling": self.tool_calling,
            "vision": self.vision, "reasoning": self.reasoning,
            "server_tools": list(self.server_tools), "files": self.files,
            "ocr": self.ocr, "asr": self.asr, "tts": self.tts,
            "responses_previous_id": self.responses_previous_id,
            "streaming": self.streaming,
        }


class ModelProvider(Protocol):
    name: str

    def complete(self, request: ModelRequest) -> ModelReply: ...
    def capabilities(self) -> ProviderCapabilities: ...


def parse_arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            return {"_raw": value}
    return {}


def extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") in ("text", "output_text", "input_text"):
                    pieces.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                pieces.append(part)
        return "".join(pieces)
    return str(content or "")
