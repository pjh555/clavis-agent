from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.base import ModelReply, ProviderCapabilities
from aif.terminal.vision_detector import VisionControlDetector


class FakeProvider:
    def capabilities(self):
        return ProviderCapabilities(vision=True)

    def complete(self, request):
        return ModelReply(text='[{"text":"保存","role":"button",'
                               '"bounds":[10,20,90,50],"confidence":0.9}]')


class VisionDetectorTests(unittest.TestCase):
    def test_detects_boxes_from_model_json(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "screen.png"
            image.write_bytes(b"not-a-real-png")
            detector = VisionControlDetector(
                provider_getter=lambda: FakeProvider(),
                capture=lambda: {"ok": True, "path": str(image)})
            boxes = detector.detect()
            self.assertEqual(boxes[0]["text"], "保存")
            self.assertEqual(boxes[0]["bounds"], (10, 20, 80, 30))

    def test_prepared_image_boxes_are_scaled_back(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "screen.png"
            image.write_bytes(b"x")
            detector = VisionControlDetector(
                provider_getter=lambda: FakeProvider(),
                capture=lambda: {"path": str(image)},
                prepare=lambda path: (path, 2.0, 3.0, 200, 200))
            boxes = detector.detect()
            self.assertEqual(boxes[0]["bounds"], (20, 60, 160, 90))

    def test_normalized_boxes_are_mapped_to_original(self):
        class Normalized(FakeProvider):
            def complete(self, request):
                return ModelReply(text='[{"text":"OK","bounds":[100,200,300,400]}]')

        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "screen.png"
            image.write_bytes(b"x")
            detector = VisionControlDetector(
                provider_getter=lambda: Normalized(),
                capture=lambda: {"path": str(image)},
                prepare=lambda path: (path, 2.0, 2.0, 100, 100),
                screen_size=lambda: (200, 200))
            boxes = detector.detect()
            self.assertEqual(boxes[0]["bounds"], (20, 40, 40, 40))

    def test_no_vision_capability_returns_empty(self):
        class NoVision(FakeProvider):
            def capabilities(self):
                return ProviderCapabilities(vision=False)

        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "screen.png"
            image.write_bytes(b"x")
            detector = VisionControlDetector(
                provider_getter=lambda: NoVision(),
                capture=lambda: {"path": str(image)})
            self.assertEqual(detector.detect(), [])


if __name__ == "__main__":
    unittest.main()
