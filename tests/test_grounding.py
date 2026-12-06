from __future__ import annotations

import unittest
from pathlib import Path

from aif.grounding import (CompositeGrounding, FixtureGrounding, GroundedElement,
                           GroundedScene, GroundingPolicy)


class GroundingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = FixtureGrounding(
            Path(__file__).resolve().parent / "fixtures/grounding_desktop.json")

    def test_fixture_locate_by_text(self):
        scene = self.fixture.observe("desktop")
        found = CompositeGrounding.locate(scene, "保存")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, "save")

    def test_low_confidence_non_actionable_is_not_located(self):
        scene = self.fixture.observe("desktop")
        self.assertIsNone(CompositeGrounding.locate(scene, "删除"))

    def test_confidence_threshold_rejects_low_confidence_click(self):
        scene = GroundedScene("x", (
            GroundedElement("low", "button", "保存", (0, 0, 10, 10), (5, 5),
                            0.2, "ocr", True),))
        self.assertIsNone(CompositeGrounding.locate(scene, "保存"))
        self.assertIsNotNone(CompositeGrounding.locate(
            scene, "保存", GroundingPolicy(min_confidence=0.1)))

    def test_composite_deduplicates_by_iou(self):
        class Source:
            def observe(self, target, *, budget_ms=2000):
                return GroundedScene(target, (
                    GroundedElement("a", "button", "保存", (0, 0, 100, 40),
                                    (50, 20), 0.9, "a11y"),
                ))

        class Ocr:
            def observe(self, target, *, budget_ms=2000):
                return GroundedScene(target, (
                    GroundedElement("b", "button", "保存", (2, 1, 99, 39),
                                    (51, 20), 0.5, "ocr"),
                ))

        scene = CompositeGrounding([("a11y", Source()), ("ocr", Ocr())]).observe("x")
        self.assertEqual(len(scene.elements), 1)
        self.assertEqual(scene.elements[0].source, "a11y")


    def test_linux_grounding_includes_vision_source(self):
        from aif.terminal.linux_grounding import LinuxGrounding
        from aif.terminal.vision_grounding import VisionGrounding

        vision = VisionGrounding(lambda target: [
            {"text": "播放", "bounds": (1, 2, 10, 10), "confidence": 0.8}])
        grounding = LinuxGrounding(windows=lambda: [], vision=vision)
        scene = grounding.observe("desktop")
        self.assertEqual(scene.elements[0].text, "播放")
        self.assertEqual(scene.elements[0].source, "vision")


if __name__ == "__main__":
    unittest.main()
