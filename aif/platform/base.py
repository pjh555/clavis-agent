"""L1 - Platform Abstraction Layer contracts.

Concrete adapters live next to this file.  The rest of AIF only sees this
interface, so Android, OpenXR or a headless daemon can be added without
touching intent, planning or capability code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class WindowInfo:
    id: str
    title: str = ""
    app_id: str = ""
    focused: bool = False
    workspace: str = ""
    bounds: dict[str, Any] = field(default_factory=dict)
    pid: int | None = None

    def as_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "app_id": self.app_id,
                "focused": self.focused, "workspace_id": self.workspace,
                **({"pid": self.pid} if self.pid else {})}


@dataclass
class AudioSink:
    name: str
    description: str = ""
    default: bool = False
    volume: int = 0
    muted: bool = False


class PlatformAdapter(Protocol):
    def id(self) -> str: ...
    def environment(self) -> dict: ...
    def list_windows(self) -> list[WindowInfo]: ...
    def focus_window(self, window_id: str) -> bool: ...
    def close_window(self, window_id: str) -> bool: ...
    def open_app(self, name: str = "", desktop_id: str = "", command: str = "") -> dict: ...
    def open_url(self, url: str) -> dict: ...
    def type_text(self, text: str) -> dict: ...
    def press_key(self, key: str) -> dict: ...
    def clipboard_get(self) -> str: ...
    def clipboard_set(self, text: str) -> dict: ...
    def list_audio(self) -> list[AudioSink]: ...
    def set_volume(self, percent: int) -> dict: ...


class CompositePlatform:
    """Routes calls to the first adapter that supports the target."""

    def __init__(self):
        self._adapters: list[PlatformAdapter] = []

    def add(self, adapter: PlatformAdapter) -> None:
        self._adapters.append(adapter)

    def adapters(self) -> list[PlatformAdapter]:
        return list(self._adapters)

    def environment(self) -> dict:
        merged: dict = {"adapters": [adapter.id() for adapter in self._adapters]}
        for adapter in self._adapters:
            try:
                merged.update(adapter.environment() or {})
            except Exception as error:
                merged.setdefault("errors", []).append(f"{adapter.id()}: {error}")
        return merged

    def __getattr__(self, name: str):
        for adapter in self._adapters:
            if hasattr(adapter, name):
                return getattr(adapter, name)
        raise AttributeError(name)
