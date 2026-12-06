from __future__ import annotations

import time
import unittest

from aif.surfaces.captions import LiveCaptionService


class CaptionTests(unittest.TestCase):
    def make_service(self, items):
        queue = list(items)

        def transcribe(source, target):
            if queue:
                return queue.pop(0)
            return {"ok": False, "silent": True}

        return LiveCaptionService(transcribe=transcribe,
                                  translate=lambda text, target: "[" + target + "] " + text)

    def wait_for(self, service, count, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if len(service.state()["segments"]) >= count:
                return
            time.sleep(0.02)
        self.fail(f"expected {count} segments, got {service.state()['segments']}")

    def test_segments_and_translation(self):
        service = self.make_service([
            {"ok": True, "text": "hello", "engine": "fake"},
            {"ok": True, "text": "world", "engine": "fake"},
        ])
        service.start(source="mic", translate_to="zh")
        self.wait_for(service, 2)
        state = service.state()
        self.assertTrue(state["active"])
        self.assertEqual([item["text"] for item in state["segments"]],
                         ["hello", "world"])
        self.assertEqual(state["segments"][0]["translation"], "[zh] hello")
        service.stop()
        self.assertFalse(service.state()["active"])

    def test_silent_result_does_not_add_segment(self):
        service = self.make_service([{"ok": False, "silent": True}])
        service.start()
        time.sleep(0.2)
        self.assertEqual(service.state()["segments"], [])
        self.assertEqual(service.state()["error"], "")
        service.stop()

    def test_error_is_exposed(self):
        service = self.make_service([{"ok": False, "error": "microphone busy"}])
        service.start()
        deadline = time.time() + 1
        while time.time() < deadline and service.state()["error"] == "":
            time.sleep(0.02)
        self.assertIn("microphone", service.state()["error"])
        service.stop()

    def test_clear(self):
        service = self.make_service([{"ok": True, "text": "one"}])
        service.start()
        self.wait_for(service, 1)
        service.clear()
        self.assertEqual(service.state()["segments"], [])
        service.stop()


if __name__ == "__main__":
    unittest.main()
