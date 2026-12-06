from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.surfaces.guide import GuideService
from aif.surfaces.guide_memory import GuideMemory


class Reply:
    def __init__(self, text):
        self.text = text


class Provider:
    name = "fake"

    def __init__(self):
        self.calls = 0

    def complete(self, request):
        self.calls += 1
        return Reply('{"instruction":"click Next","target":"Next","done":false,"risk":"low"}')


class GuideMemoryTests(unittest.TestCase):
    def test_same_screen_reuses_step_without_model(self):
        with tempfile.TemporaryDirectory() as temp:
            provider = Provider()
            service = GuideService(
                capture=lambda geometry, screen: {"ok": True, "path": "/tmp/s.png"},
                ocr=lambda path, purpose: ("Settings\nNext", 0),
                provider_getter=lambda: provider,
                memory=GuideMemory(Path(temp) / "aif.sqlite3"))
            first = service.step("turn off bluetooth")
            second = service.step("turn off bluetooth")
            self.assertEqual(first["instruction"], "click Next")
            self.assertEqual(second["instruction"], "click Next")
            self.assertEqual(second["engine"], "memory")
            self.assertEqual(provider.calls, 1)


if __name__ == "__main__":
    unittest.main()
