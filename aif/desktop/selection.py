"""Read a local text selection without capturing or uploading the screen."""
from __future__ import annotations

import threading
import time
from contextlib import suppress
from typing import Callable, Protocol

from .protocol import failure


class SelectionAdapter(Protocol):
    def focus_window(self, window_id: str) -> bool: ...
    def clipboard_snapshot(self) -> str: ...
    def clipboard_get(self) -> str: ...
    def clipboard_set(self, text: str) -> dict: ...


# HTTP and tool requests can arrive concurrently. Serialize select/copy/restore.
_selection_lock = threading.Lock()


def read_focused_text(platform: SelectionAdapter, *, permissions: dict,
                      focused_window: Callable[[], int | None],
                      send_key: Callable[[str, tuple[str, ...]], dict],
                      window_id: int | None = None, max_chars: int = 24000,
                      sleep: Callable[[float], None] = time.sleep) -> dict:
    """Copy only a fresh selection. Never interpret previous clipboard data as a document."""
    if not all(permissions.get(flag, True) for flag in ("enabled", "allow_input", "allow_clipboard")):
        return failure("forbidden", "读取应用文字需要开启电脑操作、输入和剪贴板权限")
    track_focus = permissions.get("allow_windows", True)
    if window_id is not None:
        if not track_focus:
            return failure("forbidden", "窗口操作未启用")
        if type(window_id) is not int or not 0 < window_id < 2**64:
            return failure("invalid_request", "窗口 id 无效")

    with _selection_lock:
        try:
            previous = platform.clipboard_snapshot()
            if window_id is not None:
                if not platform.focus_window(str(window_id)):
                    return failure("focus_failed", "无法聚焦目标窗口")
                sleep(0.2)
            target = focused_window() if track_focus else None
            if window_id is not None and target != window_id:
                return failure("focus_failed", "未能确认目标窗口焦点")

            def same_window() -> bool:
                return target is None or focused_window() == target

            if not send_key("a", ("ctrl",)).get("ok"):
                return failure("input_failed", "无法发送 Ctrl+A")
            try:
                sleep(0.08)
                if not same_window() or platform.clipboard_get() != previous:
                    return failure("changed", "窗口或剪贴板已改变，已取消复制")
                if not send_key("c", ("ctrl",)).get("ok"):
                    return failure("input_failed", "无法发送 Ctrl+C")
                sleep(0.35)
                if not same_window():
                    return failure("changed", "复制时焦点已移动，未读取新窗口内容")
                copied = platform.clipboard_get()
            finally:
                # A failed selection cleanup must not prevent restoration.
                with suppress(RuntimeError, OSError, ValueError):
                    if same_window():
                        send_key("Left", ())

            if copied == previous:
                return failure("unverified", "剪贴板内容未变化，无法确认应用已复制")
            # Wayland has no atomic compare-and-set. Recheck the observed
            # text immediately before restoring to catch intervening copies.
            if not same_window() or platform.clipboard_get() != copied:
                return failure("changed", "窗口或剪贴板已改变，已保留新的剪贴板内容")
            restored = platform.clipboard_set(previous)
            if not restored.get("ok") or platform.clipboard_get() != previous:
                return failure("restore_failed", "未能确认已恢复原剪贴板，请检查剪贴板")
        except (RuntimeError, OSError, ValueError):
            return failure("unavailable", "无法安全读取或恢复文本剪贴板，已停止操作")

    if not copied.strip():
        return failure("empty", "没有读取到应用文字")
    limit = max(1, min(120000, max_chars))
    return {"ok": True, "output": {
        "text": copied[:limit], "chars": len(copied), "truncated": len(copied) > limit,
        "clipboard_restored": True, "source": "clipboard",
    }}
