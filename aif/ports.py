"""Ports for the terminal adapter (hexagonal architecture).

Core orchestration (aif.terminal.application) depends only on these protocols.
The terminal adapter (clavis-agentd.py) implements them with niri / AT-SPI /
adb / DeepSeek / HTTP specifics.  Nothing in the core imports agentd.
"""
from __future__ import annotations

from typing import Any, Callable, Protocol


class ConfigPort(Protocol):
    def get(self) -> dict[str, Any]: ...


class ModelPort(Protocol):
    def complete(self, prompt: str, *, max_tokens: int, temperature: float,
                 surface: str) -> dict[str, Any] | None: ...


class ToolPort(Protocol):
    def execute(self, name: str, arguments: dict[str, Any], *,
                operation_id: str = "", authorize: Callable[[], bool] | None = None) -> dict[str, Any]: ...


class PerceptionPort(Protocol):
    def focused_window(self) -> dict[str, Any]: ...

    def a11y(self, *, limit: int = 2000) -> dict[str, Any]: ...

    def ocr(self) -> str: ...

    def android_foreground(self) -> dict[str, Any]: ...

    def mpris(self) -> list[dict[str, Any]]: ...

    def installed_apps(self) -> list[dict[str, Any]]: ...

    def recent_activity(self) -> list[dict[str, Any]]: ...

    def knowledge_search(self, query: str, limit: int) -> list[dict[str, Any]]: ...

    def knowledge_remember(self, value: str, *, domain: str, source: str,
                           confidence: float) -> None: ...
