"""Explicit allowlist for third-party / MCP tools (Codex route-whitelist style).

No extension capability is trusted by default. A tool must be named in
``extensions.allowed_tools``; destructive verbs are refused even if listed.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any


_WRITE_HINTS = ("delete", "remove", "uninstall", "install", "send", "write",
                "set_", "shell", "format", "reset")


class ExtensionPolicy:
    def __init__(self, config_provider: Callable[[], Mapping[str, Any]]):
        self.config_provider = config_provider

    def _config(self) -> Mapping[str, Any]:
        try:
            return self.config_provider() or {}
        except Exception:
            return {}

    def allowed(self) -> set[str]:
        config = self._config()
        section = config.get("extensions")
        if not isinstance(section, Mapping):
            return set()
        return {str(item) for item in (section.get("allowed_tools") or []) if str(item)}

    def is_write_tool(self, name: str) -> bool:
        lowered = str(name or "").casefold()
        return any(hint in lowered for hint in _WRITE_HINTS)

    def allows(self, name: str) -> bool:
        tool = str(name or "")
        if not tool.startswith("mcp__"):
            return True
        return tool in self.allowed() and not self.is_write_tool(tool)
