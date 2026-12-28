"""Bridge capability calls to the real platform adapter (Linux first).

The adapters in ``aif/platform`` used to be built only for ``status()``. This
bridge makes them the first execution path for desktop tools; daemon helpers
remain as a compatibility fallback when an adapter does not support a call.
"""
from __future__ import annotations

from typing import Any

from ..platform.base import WindowInfo


class PlatformToolBridge:
    def __init__(self, platform: Any):
        self.platform = platform

    def _call(self, method: str, *args: Any, **kwargs: Any) -> dict:
        handler = getattr(self.platform, method, None)
        if not callable(handler):
            return {"ok": False, "unsupported": True,
                    "error": f"platform unsupported: {method}"}
        try:
            result = handler(*args, **kwargs)
        except Exception as error:
            return {"ok": False, "error": str(error)}
        if isinstance(result, dict):
            if result.get("ok") is True:
                return result
            detail = result.get("error") or result.get("stderr") or f"platform {method} failed"
            return {**result, "ok": False, "error": detail}
        if result is False or result is None:
            return {"ok": False, "error": f"platform {method} failed"}
        return {"ok": True, "output": result}

    def list_windows(self) -> dict:
        result = self._call("list_windows")
        if not result["ok"]:
            return result
        raw = result.get("output")
        if not isinstance(raw, list):
            return {"ok": False, "error": "invalid window list"}
        windows = []
        for item in raw:
            if isinstance(item, WindowInfo):
                windows.append(item.as_dict())
            elif isinstance(item, dict) and item.get("id") is not None:
                windows.append({"id": item["id"], "title": item.get("title") or "",
                                **({"pid": item["pid"]} if item.get("pid") else {}),
                                "app_id": item.get("app_id") or "",
                                "focused": bool(item.get("is_focused", item.get("focused"))),
                                "workspace_id": item.get("workspace_id", item.get("workspace"))})
            else:
                return {"ok": False, "error": "invalid window record"}
        return {"ok": True, "output": windows}

    def _bool_action(self, method: str, window_id: str) -> dict:
        result = self._call(method, window_id)
        if not result["ok"]:
            return result
        value = result.get("output", True)
        if not value:
            return {"ok": False, "error": f"platform {method} failed"}
        return {"ok": True, "output": value if isinstance(value, str) else method}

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
        if not result["ok"]:
            return result
        if not isinstance(result.get("output"), str):
            return {"ok": False, "error": "invalid clipboard result"}
        return {"ok": True, "output": result["output"]}

    def open_app(self, desktop_id: str) -> dict:
        return self._call("open_app", desktop_id=desktop_id)

    def open_url(self, url: str) -> dict:
        return self._call("open_url", url)

    def set_audio_volume(self, percent: int) -> dict:
        return self._call("set_volume", percent)

    # Android single-step actions. Text/keyevent intentionally stay on the
    # daemon helper because it handles CJK input and the full keycode table.
    def android_current_activity(self) -> dict:
        result = self._call("current_activity")
        if not result["ok"]:
            return result
        text = str(result.get("output") or "").strip()
        return {"ok": True, "output": text or "unknown"}

    def android_tap(self, x: int, y: int) -> dict:
        return self._call("tap", x, y)

    def android_swipe(self, x1: int, y1: int, x2: int, y2: int,
                      duration_ms: int = 300) -> dict:
        return self._call("swipe", x1, y1, x2, y2, duration_ms)
