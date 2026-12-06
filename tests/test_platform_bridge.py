from __future__ import annotations

import unittest

from aif.platform.base import WindowInfo
from aif.terminal.platform_bridge import PlatformToolBridge


class FakePlatform:
    def __init__(self):
        self.calls = []

    def list_windows(self):
        return [WindowInfo("7", "OpenCode", "ai.opencode.desktop", True, "1")]

    def focus_window(self, window_id):
        self.calls.append(("focus", window_id))
        return True

    def close_window(self, window_id):
        self.calls.append(("close", window_id))
        return True

    def type_text(self, text):
        self.calls.append(("type", text))
        return {"ok": True, "output": text}

    def clipboard_get(self):
        return "hello"

    def clipboard_set(self, text):
        self.calls.append(("clip", text))
        return {"ok": True}

    def open_url(self, url):
        self.calls.append(("url", url))
        return {"ok": True}

    def current_activity(self):
        return "topResumedActivity=com.tencent.tmgp.sgame/.SGameActivity"

    def tap(self, x, y):
        self.calls.append(("tap", x, y))
        return {"ok": True}

    def swipe(self, x1, y1, x2, y2, duration_ms=300):
        self.calls.append(("swipe", x1, y1, x2, y2, duration_ms))
        return {"ok": True}


class PlatformBridgeTests(unittest.TestCase):
    def test_list_windows_shape(self):
        result = PlatformToolBridge(FakePlatform()).list_windows()
        self.assertTrue(result["ok"])
        self.assertEqual(result["output"][0]["title"], "OpenCode")
        self.assertEqual(result["output"][0]["app_id"], "ai.opencode.desktop")

    def test_window_actions(self):
        platform = FakePlatform()
        bridge = PlatformToolBridge(platform)
        self.assertTrue(bridge.focus_window("7")["ok"])
        self.assertTrue(bridge.close_window("7")["ok"])
        self.assertEqual(platform.calls, [("focus", "7"), ("close", "7")])

    def test_clipboard_and_text(self):
        platform = FakePlatform()
        bridge = PlatformToolBridge(platform)
        self.assertEqual(bridge.get_clipboard()["output"], "hello")
        self.assertTrue(bridge.set_clipboard("x")["ok"])
        self.assertTrue(bridge.type_text("hi")["ok"])

    def test_android_actions(self):
        platform = FakePlatform()
        bridge = PlatformToolBridge(platform)
        self.assertIn("SGameActivity", bridge.android_current_activity()["output"])
        self.assertTrue(bridge.android_tap(10, 20)["ok"])
        self.assertTrue(bridge.android_swipe(1, 2, 3, 4, 500)["ok"])
        self.assertEqual(platform.calls[-2], ("tap", 10, 20))
        self.assertEqual(platform.calls[-1], ("swipe", 1, 2, 3, 4, 500))

    def test_unsupported_capability(self):
        result = PlatformToolBridge(object()).list_windows()
        self.assertFalse(result["ok"])
        self.assertIn("unsupported", result["error"])


if __name__ == "__main__":
    unittest.main()
