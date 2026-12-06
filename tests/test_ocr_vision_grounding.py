from __future__ import annotations

import unittest

from aif.grounding import CompositeGrounding, GroundedScene
from aif.terminal.ocr_grounding import OcrGrounding
from aif.terminal.vision_grounding import VisionGrounding


class OcrVisionGroundingTests(unittest.TestCase):
    def test_ocr_boxes_become_elements_and_fuse(self):
        ocr = OcrGrounding(lambda: [
            {"text": "保存", "bounds": (100, 200, 80, 30), "confidence": 0.55},
        ])
        scene = ocr.observe("desktop")
        self.assertEqual(scene.elements[0].text, "保存")
        found = CompositeGrounding.locate(scene, "保存")
        self.assertIsNotNone(found)
        self.assertEqual(found.source, "ocr")

    def test_vision_detector_is_injected(self):
        vision = VisionGrounding(lambda target: [
            {"text": "播放", "bounds": (10, 10, 20, 20), "role": "button"},
        ])
        scene = vision.observe("android")
        self.assertEqual(scene.elements[0].center, (20, 20))
        self.assertEqual(scene.elements[0].source, "vision")


if __name__ == "__main__":
    unittest.main()
