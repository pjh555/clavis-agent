"""Bridge capability calls to the real platform adapter (Linux first).

The adapters in ``aif/platform`` used to be built only for ``status()``. This
bridge makes them the first execution path for desktop tools; daemon helpers
remain as a compatibility fallback when an adapter does not support a call.
"""
from __future__ import annotations

from typing import Any


class PlatformToolBridge:
    def __init__(self, platform: Any):
        self.platform = platform

    def _call(self, method: str, *args: Any, **kwargs: Any) -> dict:
        handler = getattr(self.platform, method, None)
        if not callable(handler):
            return {"ok": False, "error": f"platform unsupported: {method}"}
        try:
            result = handler(*args, **kwargs)
        except Exception as error:
            return {"ok": False, "error": str(error)}
        return result if isinstance(result, dict) else {"ok": True, "output": result}

    def list_windows(self) -> dict:
        result = self._call("list_windows")
        if not result.get("ok") and "output" not in result:
            return result
        raw = result.get("output")
        if not isinstance(raw, list):
            return {"ok": False, "error": "invalid window list"}
        windows = []
        for item in raw:
            if isinstance(item, dict):
                windows.append({"id": item.get("id"), "title": item.get("title", ""),
                                "app_id": item.get("app_id", ""),
                                "focused": item.get("is_focused", item.get("focused", False)),
                                "workspace_id": item.get("workspace_id")})
            else:
                windows.append({"id": getattr(item, "id", ""),
                                "title": getattr(item, "title", ""),
                                "app_id": getattr(item, "app_id", ""),
                                "focused": bool(getattr(item, "focused", False)),
                                "workspace_id": getattr(item, "workspace", "")})
        return {"ok": True, "output": windows}

    def _bool_action(self, method: str, window_id: str) -> dict:
        result = self._call(method, window_id)
        if result.get("error"):
            return result
        value = result.get("output", result.get("ok"))
        if value:
            return {"ok": True, "output": value if isinstance(value, str) else method}
        return {"ok": False, "error": f"platform {method} failed"}

    def focus_window(self, window_id: str) -> dict:
        return self._bool_action("focus_window", window_id)

    def close_window(self, window_id: str) -> dict:
        return self._bool_action("close_window", window_id)

    def type_text(self, text: str) -> dict:
        return self._call("type_text", text)

    def press_key(self, key: str) -> dict:
        return self._call("press_key", key)

    def set_clipboard(self, text: str) -> dict:
        return self._call("clipboard_set", text)

    def get_clipboard(self) -> dict:
        result = self._call("clipboard_get")
        if result.get("error"):
            return result
        return {"ok": True, "output": str(result.get("output") or "")}

    def open_url(self, url: str) -> dict:
        return self._call("open_url", url)

    def set_audio_volume(self, percent: int) -> dict:
        return self._call("set_volume", percent)

    # Android single-step actions. Text/keyevent intentionally stay on the
    # daemon helper because it handles CJK input and the full keycode table.
    def android_current_activity(self) -> dict:
        result = self._call("current_activity")
        if result.get("error"):
            return result
        text = str(result.get("output") or "").strip()
        return {"ok": True, "output": text or "unknown"}

    def android_tap(self, x: int, y: int) -> dict:
        return self._call("tap", x, y)

    def android_swipe(self, x1: int, y1: int, x2: int, y2: int,
                      duration_ms: int = 300) -> dict:
        return self._call("swipe", x1, y1, x2, y2, duration_ms)
